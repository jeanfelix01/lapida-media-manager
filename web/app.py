"""Web frontend for media-manager.

Provides:
- HTML UI to edit config.ini
- Run run_sma_series.py with live short-log streaming (SSE)
- Windows-friendly, no Docker required.
"""

from __future__ import annotations

import configparser
import hmac
import json
import ntpath
import os
import posixpath
import queue
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from flask import Flask, jsonify, render_template, request, Response

import acervo
from acervo_jobs import AnalysisRuns, SearchRuns
from arr_unmonitor import unmonitor_episode, unmonitor_movie
from automation import (DEFAULT_SKIP_GROUPS, AutoQueue, acervo_blocked, active_ids, is_resuming, item_category, jumps_queue, item_kind, item_label,
                        items_from_radarr_webhook,
                        in_window, items_from_webhook, new_item, new_movie_item, queue_positions,
                        rclone_remote_path)
import settings_store
from sma_updates import SmaUpdates
from queue_db import DbAutoQueue
from store import Store, fold as store_fold, open_store
from notify import TelegramConfig, format_failure, format_job_done, format_warning
from notify import _ssl_context as notify_ssl_context
from notify import send as notify_send
from settings_store import INI_LOCK, write_ini_updates
from automation_worker import (
    BATCH_MAX as AUTO_BATCH_MAX,
    UNMONITOR_FIRST_DELAY,
    AutoWorker,
    WorkerDeps,
    plex_refresh,
    plex_sessions,
    rclone_delete,
    rclone_exists,
    rclone_head,
    rclone_size,
    radarr_rescan,
    sonarr_rescan,
)

app = Flask(__name__)

# Paths relative to this file
WEB_DIR = Path(__file__).resolve().parent
PROJECT_DIR = WEB_DIR.parent
SICKBEARD_DIR = PROJECT_DIR / "sickbeard"
RUNNER_SCRIPT = SICKBEARD_DIR / "run_sma_series.py"
CONFIG_INI = SICKBEARD_DIR / "config.ini"
# Every credential (Sonarr/Radarr/Plex/qBittorrent/Telegram/webhook) lives here, never in git.
SECRETS_INI = PROJECT_DIR / "secrets.ini"
PROFILES_DIR = SICKBEARD_DIR / "sma-h264" / "config"
settings_store.configure_secrets(CONFIG_INI, SECRETS_INI)
# SMA updates (sickbeard/sma_manager.py): banner + "Atualizar agora" in the panel.
sma_updates = SmaUpdates(SICKBEARD_DIR / "sma_manager.py")

# In-memory job storage. Good enough for a single-user local tool.
jobs: dict[str, dict] = {}

# SQLite store (queue, jobs, per-file history). Opened by init_store() when the server starts.
store: Store | None = None

# Persisted job state so sessions survive page refreshes and server restarts.
JOB_STATE_FILE = WEB_DIR / "jobs.json"
SERIES_STATE_FILE = WEB_DIR / "series.json"
MAX_JOBS = 20
MAX_DB_JOBS = 200  # jobs kept in the database (memory keeps MAX_JOBS)
MAX_JOB_HISTORY = 750
_state_lock = threading.RLock()

# Local filesystem scanning and analysis caches.
FFPROBE_CACHE_FILE = WEB_DIR / "ffprobe_cache.json"
LIBRARY_STATE_FILE = WEB_DIR / "library_state.json"
VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".m4v"}
SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".smi"}
ANIME_KEYWORDS = {"anime", "donghua"}


def _jobs_to_serializable() -> dict:
    """Return a dict of jobs with only serializable/persisted fields."""
    serializable: dict = {}
    ordered = sorted(jobs.items(), key=lambda item: item[1].get("start_time") or 0, reverse=True)
    kept = [item for item in ordered if item[1].get("running")]
    kept.extend(item for item in ordered if not item[1].get("running") and item not in kept)
    for job_id, job in kept[:MAX_JOBS]:
        serializable[job_id] = {
            "job_id": job_id,
            "running": job.get("running", False),
            "exit_code": job.get("exit_code"),
            "cmd": job.get("cmd", []),
            "start_time": job.get("start_time"),
            "end_time": job.get("end_time"),
            "current_file": job.get("current_file"),
            "progress": job.get("progress"),
            "stage": job.get("stage"),
            "upload": job.get("upload"),
            "last_message": job.get("last_message"),
            "total_files": job.get("total_files", 0),
            "successful_files": job.get("successful_files", 0),
            "failed_files": job.get("failed_files", 0),
            "skipped_files": job.get("skipped_files", 0),
            "history": job.get("history", [])[-MAX_JOB_HISTORY:],
            "next_seq": job.get("next_seq", 1),
            "series_events": job.get("series_events", [])[-50:],
        }
    return serializable


def _load_jobs() -> dict:
    """The MAX_JOBS most recent jobs from the database (same shape jobs.json had)."""
    if store is None:
        return {}
    rows = store.query("SELECT job_id, data FROM jobs ORDER BY start_time DESC LIMIT ?", (MAX_JOBS,))
    out = {}
    for row in rows:
        try:
            out[row["job_id"]] = json.loads(row["data"])
        except ValueError:
            continue
    return out


def _save_jobs() -> None:
    if store is None:
        return
    try:
        with _state_lock:
            data = _jobs_to_serializable()
            with store.write() as conn:
                for job_id, job in data.items():
                    conn.execute(
                        """INSERT INTO jobs(job_id, start_time, end_time, running, exit_code, data)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(job_id) DO UPDATE SET start_time=excluded.start_time, end_time=excluded.end_time,
                        running=excluded.running, exit_code=excluded.exit_code, data=excluded.data""",
                        (job_id, job.get("start_time"), job.get("end_time"), int(bool(job.get("running"))),
                         job.get("exit_code"), json.dumps(job, ensure_ascii=False)),
                    )
                conn.execute("DELETE FROM jobs WHERE job_id NOT IN "
                             "(SELECT job_id FROM jobs ORDER BY start_time DESC LIMIT ?)", (MAX_DB_JOBS,))
    except Exception as exc:  # noqa: BLE001 - persistence must never break a job stream
        print(f"[store] falha ao salvar jobs: {exc}", flush=True)


def _restore_jobs(persisted: dict) -> None:
    """Load previous jobs on startup so the UI can reconnect to a still-running session."""
    for job_id, data in persisted.items():
        # Queues cannot be persisted; they will be recreated if a client reconnects.
        data["queue"] = None
        data["running"] = False
        data["history"] = data.get("history", [])[-MAX_JOB_HISTORY:]
        data["next_seq"] = max((item.get("seq", 0) for item in data["history"]), default=0) + 1
        jobs[job_id] = data


def _default_config() -> dict:
    return {
        "origin_path": "",
        "work_dir": "",
        "delete_original": False,
        "mode": "full",
        "platform_target": "auto",
        "recursive": False,
        "series_name": "",
        "tvdbid": "",
        "skip_tag": "",
        "sonarr_host": "localhost",
        "sonarr_port": 8989,
        "sonarr_apikey": "",
        "sonarr_ssl": False,
        "sonarr_webroot": "",
        "sonarr_path_root": "",
        "local_path_root": "",
        "auto_work_dir": "",
        "min_size_mb": 0,
    }


def release_tag(raw) -> str:
    """Tag of converted file names, normalized like the runner: '' (no tag) or '-Name'."""
    text = str(raw or "").strip().strip("-").strip()
    return f"-{text}" if text else ""


def read_config() -> dict:
    cfg = _default_config()
    if not CONFIG_INI.is_file():
        return cfg

    try:
        parser = settings_store.read_ini(CONFIG_INI)  # with the secrets from secrets.ini
    except configparser.Error as exc:
        # If config.ini is corrupted, return defaults and log a warning.
        print(f"AVISO: config.ini com erro de parse: {exc}. Usando valores padrao.")
        return cfg

    if parser.has_section("Paths"):
        cfg["origin_path"] = parser.get("Paths", "origin_path", fallback="").strip()
        cfg["work_dir"] = parser.get("Paths", "work_dir", fallback="").strip()

    if parser.has_section("Behavior"):
        cfg["delete_original"] = parser.getboolean("Behavior", "delete_original", fallback=False)
        cfg["mode"] = parser.get("Behavior", "mode", fallback="full").strip()
        cfg["platform_target"] = parser.get("Behavior", "platform_target", fallback="auto").strip()
        cfg["recursive"] = parser.getboolean("Behavior", "recursive", fallback=False)
        cfg["series_name"] = parser.get("Behavior", "series_name", fallback="").strip()
        cfg["tvdbid"] = parser.get("Behavior", "tvdbid", fallback="").strip()
        cfg["skip_tag"] = release_tag(parser.get("Behavior", "skip_tag", fallback=""))
        cfg["sonarr_host"] = parser.get("Behavior", "sonarr_host", fallback="localhost").strip()
        cfg["sonarr_port"] = parser.getint("Behavior", "sonarr_port", fallback=8989)
        cfg["sonarr_apikey"] = parser.get("Behavior", "sonarr_apikey", fallback="").strip()
        cfg["sonarr_ssl"] = parser.getboolean("Behavior", "sonarr_ssl", fallback=False)
        cfg["sonarr_webroot"] = parser.get("Behavior", "sonarr_webroot", fallback="").strip()
        cfg["sonarr_path_root"] = parser.get("Behavior", "sonarr_path_root", fallback="").strip()
        cfg["local_path_root"] = parser.get("Behavior", "local_path_root", fallback="").strip()
        cfg["auto_work_dir"] = parser.get("Behavior", "auto_work_dir", fallback="").strip()
        cfg["min_size_mb"] = parser.getint("Behavior", "min_size_mb", fallback=0)

    return cfg


def _default_config_text(data: dict) -> str:
    """Generate a clean config.ini from scratch with inline comments."""
    return f"""[Paths]
# Pasta de origem dos arquivos (pode ser mount de nuvem: raidrive, rclone, etc.)
# Se preenchido, ativa o modo cloud automatico (nao e necessario passar --input)
origin_path = {str(data.get("origin_path", "")).strip()}

# Pasta local onde ocorre a conversao (deve estar no disco local, nao na nuvem)
work_dir = {str(data.get("work_dir", "")).strip()}

[Behavior]
# Apagar arquivo original na pasta de origem apos conversao e move com sucesso
# true ou false
delete_original = {"true" if data.get("delete_original") else "false"}

# Modo de processamento: full, audio, video, legendas, full-anime, audio-anime, video-anime, legendas-anime
mode = {str(data.get("mode", "full")).strip()}

# Plataforma alvo: auto, macos, nvidia, rtx3070, qsv, qsv-fast, qsv-quality, amd, bc250, cpu
platform_target = {str(data.get("platform_target", "auto")).strip()}

# Processar subpastas recursivamente: true ou false
recursive = {"true" if data.get("recursive") else "false"}

# Nome confirmado da serie usada na busca do TVDB
series_name = {str(data.get("series_name", "")).strip()}

# TVDB ID para enriquecimento de titulo de episodio (opcional)
# Util quando o arquivo nao traz o titulo do episodio no nome
tvdbid = {str(data.get("tvdbid", "")).strip()}

# Tag no nome do arquivo que identifica que ele ja foi convertido
# O script pula arquivos se ja houver um convertido com essa tag na pasta de destino
# Deixe vazio para desativar a verificacao
skip_tag = {str(data.get("skip_tag", "")).strip()}

# Configuracao do Sonarr para o modo automatico
sonarr_host = {str(data.get("sonarr_host", "localhost")).strip()}
sonarr_port = {int(data.get("sonarr_port", 8989))}
sonarr_ssl = {"true" if data.get("sonarr_ssl") else "false"}
sonarr_webroot = {str(data.get("sonarr_webroot", "")).strip()}
# Ex: /home/usuario/MergerFS/Netfelix-Midias/  ->  Y:\\NetFelix\\Netfelix-Midias\\
sonarr_path_root = {str(data.get("sonarr_path_root", "")).strip()}
local_path_root = {str(data.get("local_path_root", "")).strip()}

# Pasta de trabalho so da automacao (vazio = usa work_dir)
auto_work_dir = {str(data.get("auto_work_dir", "")).strip()}

min_size_mb = {int(data.get("min_size_mb", 0))}
"""


_CONFIG_FIELDS: list[tuple[str, str, str]] = [
    # (section, key, kind) — kind: text | bool | int
    ("Paths", "origin_path", "text"),
    ("Paths", "work_dir", "text"),
    ("Behavior", "delete_original", "bool"),
    ("Behavior", "mode", "text"),
    ("Behavior", "platform_target", "text"),
    ("Behavior", "recursive", "bool"),
    ("Behavior", "series_name", "text"),
    ("Behavior", "tvdbid", "text"),
    ("Behavior", "skip_tag", "text"),
    ("Behavior", "sonarr_host", "text"),
    ("Behavior", "sonarr_port", "int"),
    ("Behavior", "sonarr_apikey", "text"),
    ("Behavior", "sonarr_ssl", "bool"),
    ("Behavior", "sonarr_webroot", "text"),
    ("Behavior", "sonarr_path_root", "text"),
    ("Behavior", "local_path_root", "text"),
    ("Behavior", "auto_work_dir", "text"),
    ("Behavior", "min_size_mb", "int"),
]


def _config_value(kind: str, value) -> str:
    if kind == "bool":
        return "true" if _bool_param(value) else "false"
    if kind == "int":
        return str(int(value or 0))
    return str(value if value is not None else "").strip()


def write_config(data: dict) -> None:
    """Update only the keys present in `data`; everything else in config.ini is kept.

    (Each tab sends only its own fields; writing defaults for missing keys
    used to wipe the Sonarr API key, path mapping, etc.)
    """
    updates = [
        (section, key, _config_value(kind, data[key]))
        for section, key, kind in _CONFIG_FIELDS
        if key in data
    ]
    if not updates:
        return
    try:
        write_ini_updates(CONFIG_INI, updates)
    except configparser.Error:
        # The existing file is corrupted: rewrite a clean one from the merged values.
        merged = read_config()
        merged.update(data)
        with INI_LOCK:
            CONFIG_INI.write_text(_default_config_text(merged), encoding="utf-8")
        if "sonarr_apikey" in data:  # credentials go to secrets.ini, not into the rewritten file
            write_ini_updates(CONFIG_INI, [("Behavior", "sonarr_apikey", _config_value("text", data["sonarr_apikey"]))])


def _read_json(path: Path, default):
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data) -> None:
    with _state_lock:
        temporary = path.with_suffix(path.suffix + ".tmp")
        with temporary.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        temporary.replace(path)


def _series_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "unknown"


def _record_episode(event: dict, job_id: str | None = None) -> None:
    """Store one runner event in job_files (episodes and movies) and keep series_meta current."""
    if store is None:
        return
    movie = event.get("kind") == "movie"
    series_name = str(event.get("series") or event.get("title") or "Desconhecida").strip()
    key = _series_key(series_name)

    def as_json(value):
        return json.dumps(value, ensure_ascii=False) if value is not None else None

    with store.write() as conn:
        conn.execute(
            """INSERT INTO job_files(job_id, kind, series_key, series, season, episode, title, year, tvdb_id, tmdb_id,
            status, error, mode, source, output, original_bytes, encoded_bytes, encoded_at, timings, validation)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (job_id, "movie" if movie else "episode", key, series_name, int(event.get("season") or 0),
             int(event.get("episode") or 0), event.get("title"), str(event["year"]) if event.get("year") else None,
             str(event["tvdb_id"]) if event.get("tvdb_id") else None,
             str(event["tmdb_id"]) if event.get("tmdb_id") else None, event.get("status", "success"),
             event.get("error"), event.get("mode"), event.get("source"), event.get("output"),
             int(event.get("original_bytes") or 0), int(event.get("encoded_bytes") or 0),
             event.get("encoded_at") or time.time(), as_json(event.get("timings")), as_json(event.get("validation"))),
        )
        if movie:
            return
        meta = conn.execute("SELECT tvdb_id, total_episodes FROM series_meta WHERE series_key = ?", (key,)).fetchone()
        tvdb_id = str(event.get("tvdb_id") or "") or (meta["tvdb_id"] if meta else None)
        total = max(int((meta["total_episodes"] if meta else 0) or 0), int(event.get("total_episodes") or 0)) or None
        conn.execute(
            """INSERT INTO series_meta(series_key, name, tvdb_id, total_episodes) VALUES (?, ?, ?, ?)
            ON CONFLICT(series_key) DO UPDATE SET name=excluded.name, tvdb_id=excluded.tvdb_id,
            total_episodes=excluded.total_episodes""",
            (key, series_name, tvdb_id, total),
        )
    if tvdb_id and not total:
        try:
            lookup = _tvmaze_get("lookup/shows", {"thetvdb": str(tvdb_id)})
            maze_id = lookup.get("id") if isinstance(lookup, dict) else None
            episodes = _tvmaze_get(f"shows/{maze_id}/episodes", {}) if maze_id else []
            if isinstance(episodes, list) and episodes:
                with store.write() as conn:
                    conn.execute("UPDATE series_meta SET total_episodes = ? WHERE series_key = ?", (len(episodes), key))
        except (HTTPError, URLError, TimeoutError, ValueError):
            pass


def _series_payload() -> dict:
    """Series panel computed from job_files: per episode the latest success counts; a failure
    counts only while that episode has no success. Same shape series.json produced."""
    by_key: dict[str, dict] = {}
    if store is not None:
        meta = {r["series_key"]: r for r in store.query("SELECT * FROM series_meta")}
        rows = store.query("SELECT * FROM job_files WHERE kind = 'episode' ORDER BY encoded_at, id")
        for row in rows:
            item = by_key.setdefault(row["series_key"], {
                "name": row["series"], "tvdb_id": row["tvdb_id"], "original_bytes": 0, "encoded_bytes": 0,
                "episodes": {}, "failures": {}, "last_encoded_at": None,
            })
            ep_key = f"S{int(row['season'] or 0):02d}E{int(row['episode'] or 0):02d}"
            if row["status"] == "failed":
                if ep_key not in item["episodes"]:
                    item["failures"][ep_key] = {"source": row["source"], "error": row["error"],
                                                "failed_at": row["encoded_at"]}
            else:
                item["episodes"][ep_key] = {"original_bytes": int(row["original_bytes"] or 0),
                                            "encoded_bytes": int(row["encoded_bytes"] or 0), "source": row["source"],
                                            "output": row["output"], "encoded_at": row["encoded_at"]}
                item["failures"].pop(ep_key, None)
            item["name"] = row["series"]
            item["tvdb_id"] = row["tvdb_id"] or item["tvdb_id"]
            item["last_encoded_at"] = row["encoded_at"]
        for key, item in by_key.items():
            item["original_bytes"] = sum(e["original_bytes"] for e in item["episodes"].values())
            item["encoded_bytes"] = sum(e["encoded_bytes"] for e in item["episodes"].values())
            m = meta.get(key)
            if m:
                item["tvdb_id"] = item["tvdb_id"] or m["tvdb_id"]
                if m["total_episodes"]:
                    item["total_episodes"] = int(m["total_episodes"])
    items = list(by_key.values())
    items.sort(key=lambda item: item.get("last_encoded_at") or 0, reverse=True)
    for item in items:
        encoded_count = len(item.get("episodes", {}))
        failures = item.get("failures", {})
        item["encoded_episodes"] = encoded_count
        item["failed_episodes"] = len(failures)
        item["failed_episode_numbers"] = sorted(failures)
        total_episodes = item.get("total_episodes")
        item["remaining_episodes"] = max(int(total_episodes) - encoded_count - len(failures), 0) if total_episodes else None
    total_original = sum(int(item.get("original_bytes") or 0) for item in items)
    total_encoded = sum(int(item.get("encoded_bytes") or 0) for item in items)
    last = items[0] if items else None
    return {
        "total_original_bytes": total_original,
        "total_encoded_bytes": total_encoded,
        "saved_bytes": max(total_original - total_encoded, 0),
        "series_count": len(items),
        "episode_count": sum(len(item.get("episodes", {})) for item in items),
        "last_series_original_bytes": int(last.get("original_bytes") or 0) if last else 0,
        "last_series_encoded_bytes": int(last.get("encoded_bytes") or 0) if last else 0,
        "last_series_name": last.get("name") if last else None,
        "series": items,
    }


def _tvmaze_get(path: str, params: dict[str, str]) -> object:
    url = f"https://api.tvmaze.com/{path}?{urlencode(params)}"
    req = Request(url, headers={"User-Agent": "media-manager/1.0"})
    with urlopen(req, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


def _normalize_series_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _search_tvdb(query: str, year: str = "") -> list[dict]:
    payload = _tvmaze_get("search/shows", {"q": query})
    results = []
    for entry in payload if isinstance(payload, list) else []:
        show = entry.get("show", {}) if isinstance(entry, dict) else {}
        tvdb_id = show.get("externals", {}).get("thetvdb") if isinstance(show.get("externals"), dict) else None
        if not tvdb_id:
            continue
        premiered = show.get("premiered") or ""
        results.append({
            "tvdb_id": str(tvdb_id),
            "name": show.get("name") or query,
            "year": premiered[:4],
            "status": show.get("status"),
            "network": (show.get("network") or show.get("webChannel") or {}).get("name"),
            "score": entry.get("score", 0),
            "exact": _normalize_series_name(str(show.get("name") or "")) == _normalize_series_name(query),
            "year_match": bool(year and premiered[:4] == year),
        })
    results.sort(key=lambda item: (not item["year_match"], not item["exact"], -float(item["score"] or 0)))
    return results[:10]


def _infer_series_from_origin(origin_path: str) -> tuple[str, str]:
    parts = [part.strip() for part in re.split(r"[\\/]+", origin_path.strip()) if part.strip()]
    for part in reversed(parts):
        match = re.fullmatch(r"(.+?)\s*[\[(](\d{4})[\])]", part)
        if match:
            return match.group(1).strip(), match.group(2)
    return "", ""


def _resolve_tvdb_for_config(data: dict) -> dict:
    resolved = dict(data)
    if str(resolved.get("tvdbid") or "").strip():
        return resolved
    _inferred_name, year = _infer_series_from_origin(str(resolved.get("origin_path") or ""))
    # Manual series_name overrides the folder-inferred name (explicit bypass).
    name = str(resolved.get("series_name") or "").strip() or _inferred_name
    if not name:
        return resolved
    matches = [item for item in _search_tvdb(name, year) if item["exact"] and (not year or item["year_match"])]
    if len(matches) == 1:
        resolved["series_name"] = matches[0]["name"]
        resolved["tvdbid"] = matches[0]["tvdb_id"]
    return resolved


# ── Sonarr integration ─────────────────────────────────────────


SONARR_DEFAULTS = {"sonarr_host": "localhost", "sonarr_port": 8989, "sonarr_apikey": "",
                   "sonarr_ssl": False, "sonarr_webroot": ""}


def _sonarr_config(data: dict | None = None) -> dict:
    """Effective Sonarr config: config.ini (+ secrets.ini) over the defaults. The converter profiles
    are not read: they have no credentials and SMA does not need Sonarr."""
    base = dict(SONARR_DEFAULTS)
    for key in base:
        value = (data or {}).get(key)
        if isinstance(value, bool) or (value not in (None, "")):
            base[key] = value
    return base


def _sonarr_base_url(cfg: dict) -> str:
    protocol = "https" if cfg.get("sonarr_ssl") else "http"
    host = str(cfg.get("sonarr_host", "localhost")).strip()
    # Allow the user to paste a full URL (e.g. https://host:port/sonarr) into the host field.
    host = re.sub(r"^https?://", "", host, flags=re.IGNORECASE)
    host = re.split(r"[/:]", host)[0]
    port = int(cfg.get("sonarr_port", 8989))
    webroot = str(cfg.get("sonarr_webroot", "")).strip().rstrip("/")
    if webroot and not webroot.startswith("/"):
        webroot = "/" + webroot
    return f"{protocol}://{host}:{port}{webroot}"


def _sonarr_request(
    cfg: dict,
    path: str,
    params: dict | None = None,
    method: str = "GET",
    body: dict | None = None,
) -> object:
    apikey = str(cfg.get("sonarr_apikey", "")).strip()
    if not apikey:
        raise ValueError("Sonarr API key não configurada.")
    query = f"?{urlencode(params)}" if params else ""
    url = f"{_sonarr_base_url(cfg)}/api/v3/{path}{query}"
    headers = {"X-Api-Key": apikey, "User-Agent": "media-manager/1.0"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=15) as response:
        raw = response.read()
        return json.loads(raw.decode("utf-8")) if raw else None


def _map_sonarr_path(path: str, sonarr_root: str, local_root: str) -> str:
    r"""Translate a Sonarr path to the local filesystem path.

    Example:
        Sonarr: /home/usuario/MergerFS/Netfelix-Midias/Series/E/ER (1994)/...
        Local:  Y:\NetFelix\Netfelix-Midias\Series\E\ER (1994)\...
    """
    if not sonarr_root or not local_root:
        return path
    path_fwd = path.replace("\\", "/")
    sonarr_fwd = sonarr_root.replace("\\", "/").rstrip("/")
    if path_fwd == sonarr_fwd:
        return str(Path(local_root.rstrip("\\/")))
    prefix = sonarr_fwd + "/"
    if not path_fwd.startswith(prefix):
        return path
    rel = path_fwd[len(prefix):]
    local_root_norm = local_root.rstrip("\\/")
    parts = rel.split("/") if rel else []
    return str(Path(local_root_norm).joinpath(*parts))


def _bool_param(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in ("true", "1", "yes", "on")
    return bool(value)


# ── Media analysis helpers ─────────────────────────────────────


def _run_ffprobe(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    cmd = [
        ffprobe,
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        result = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            return {"error": result.stderr.strip() or "ffprobe falhou"}
        return json.loads(result.stdout)
    except Exception as exc:
        return {"error": str(exc)}


def _load_target_profile(platform_target: str = "qsv-fast") -> dict:
    """Video/audio/subtitle targets of the platform's full profile (what the analysis compares with)."""
    modes = _modes_module()
    candidate = PROFILES_DIR / modes.PLATFORM_PROFILES.get(modes.resolve_platform(platform_target),
                                                          modes.PLATFORM_PROFILES[modes.DEFAULT_PLATFORM])
    if not candidate.is_file():
        candidate = PROFILES_DIR / "autoProcess.qsv.fast.ini"
    if not candidate.is_file():
        return {}

    parser = configparser.ConfigParser()
    try:
        parser.read(candidate, encoding="utf-8")
    except configparser.ParsingError:
        return {}

    video_codecs = [c.strip().lower() for c in parser.get("Video", "codec", fallback="h264").split(",") if c.strip()]
    max_bitrate = parser.getint("Video", "max-bitrate", fallback=2500)
    max_width = parser.getint("Video", "max-width", fallback=0)
    try:  # quality the encoder uses (QSV: -global_quality); max-bitrate only decides whether to re-encode
        crf = parser.getint("Video", "crf", fallback=None)
    except ValueError:
        crf = None
    audio_codecs = [c.strip().lower() for c in parser.get("Audio", "codec", fallback="aac").split(",") if c.strip()]
    audio_langs = [l.strip().lower() for l in parser.get("Audio", "languages", fallback="por,eng").split(",") if l.strip()]
    max_channels = parser.getint("Audio", "max-channels", fallback=2)
    sub_langs = [l.strip().lower() for l in parser.get("Subtitle", "languages", fallback="por").split(",") if l.strip()]
    sub_codecs = [c.strip().lower() for c in parser.get("Subtitle", "codec", fallback="srt").split(",") if c.strip()]
    return {
        "video_codecs": video_codecs,
        "max_bitrate": max_bitrate,
        "max_width": max_width,
        "crf": crf,
        "audio_codecs": audio_codecs,
        "audio_langs": audio_langs,
        "max_channels": max_channels,
        "sub_langs": sub_langs,
        "sub_codecs": sub_codecs,
    }


def _codec_is_video_target(codec_name: str | None, target_codecs: list[str]) -> bool:
    if not codec_name:
        return False
    c = codec_name.lower()
    for target in target_codecs:
        if target in c or c in target:
            return True
        # Normalize common aliases.
        if "h264" in target and any(x in c for x in ["h264", "x264", "avc"]):
            return True
        if "h265" in target and any(x in c for x in ["h265", "x265", "hevc"]):
            return True
    return False


def _codec_is_subtitle_target(codec_name: str | None, target_codecs: list[str]) -> bool:
    if not codec_name:
        return False
    c = codec_name.lower()
    for target in target_codecs:
        if target in c or c in target:
            return True
        # Normalize common subtitle codec aliases.
        if "srt" in target and any(x in c for x in ["srt", "subrip", "s_text/utf8", "mov_text", "text"]):
            return True
        if any(x in target for x in ["ass", "ssa"]) and any(x in c for x in ["ass", "ssa"]):
            return True
        if "pgs" in target and any(x in c for x in ["pgs", "hdmv_pgs_subtitle", "dvd_subtitle"]):
            return True
    return False


def _find_external_subtitles(video_path: Path, languages: list[str]) -> list[dict]:
    if not video_path.parent.is_dir():
        return []
    base = video_path.stem
    found = []
    for candidate in video_path.parent.iterdir():
        if not candidate.is_file():
            continue
        name_lower = candidate.name.lower()
        if candidate.suffix.lower() not in {".srt", ".ass", ".ssa", ".vtt"}:
            continue
        if not name_lower.startswith(base.lower() + ".") and not name_lower.startswith(base.lower() + "-"):
            continue
        lang = None
        for lang_code in languages:
            if lang_code in name_lower or (lang_code == "por" and any(x in name_lower for x in ["pt", "por"])):
                lang = lang_code
                break
        if lang:
            found.append({"path": str(candidate), "language": lang, "codec": candidate.suffix.lower().lstrip(".")})
    return found


def _analyze_file(path: Path, target: dict, min_size_mb: int = 0, size_override: int | None = None) -> dict:
    """ffprobe-based analysis. size_override: real size when `path` is only the head of the
    file (rclone sample); size and the container bitrate are computed from it."""
    size_bytes = size_override if size_override else (path.stat().st_size if path.is_file() else 0)
    result = {
        "path": str(path),
        "exists": path.is_file(),
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / (1024 * 1024), 2),
        "video": {"codec": None, "bitrate": None, "width": None, "height": None, "pix_fmt": None, "ok": False, "reason": None,
                  "crf": target.get("crf")},
        "audio": {"streams": [], "ok": False, "reason": None},
        "subtitle": {"streams": [], "external": [], "ok": False, "reason": None},
        "recommended_mode": "full",
        "skip": True,
        "skip_reason": None,
    }

    if not path.is_file():
        result["skip_reason"] = "arquivo não encontrado"
        return result

    below_min_size = min_size_mb > 0 and result["size_mb"] < min_size_mb

    probe = _run_ffprobe(path)
    if "error" in probe:
        result["skip"] = False
        result["skip_reason"] = None
        result["video"]["reason"] = f"ffprobe falhou: {probe['error']}"
        return result

    streams = probe.get("streams", [])
    format_info = probe.get("format", {})
    if size_override:
        try:
            format_info = dict(format_info, bit_rate=str(int(size_override * 8 / float(format_info["duration"]))))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            format_info = {k: v for k, v in format_info.items() if k != "bit_rate"}

    # Video analysis.
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video_stream:
        codec = video_stream.get("codec_name")
        bitrate = video_stream.get("bit_rate")
        if not bitrate:
            bitrate = format_info.get("bit_rate")
        try:
            bitrate_kbps = int(int(bitrate) / 1000) if bitrate else None
        except Exception:
            bitrate_kbps = None
        width = video_stream.get("width")
        height = video_stream.get("height")
        pix_fmt = video_stream.get("pix_fmt")
        result["video"].update({"codec": codec, "bitrate": bitrate_kbps, "width": width, "height": height, "pix_fmt": pix_fmt})

        video_ok = _codec_is_video_target(codec, target.get("video_codecs", ["h264"]))
        if not video_ok:
            result["video"]["reason"] = f"codec {codec or '?'} não é target"
        elif bitrate_kbps and target.get("max_bitrate") and bitrate_kbps > int(target["max_bitrate"]):
            video_ok = False
            result["video"]["reason"] = f"bitrate {bitrate_kbps} kbps acima do limite {target['max_bitrate']}"
        elif target.get("max_width") and width and int(width) > int(target["max_width"]):
            video_ok = False
            result["video"]["reason"] = f"largura {width} acima do limite {target['max_width']}"
        else:
            result["video"]["reason"] = "compatível"

        # If the file is below the minimum size and the video is already in the
        # target codec, preserve it even if bitrate/width would normally trigger
        # a reencode. H265/HEVC files are still converted to maintain compatibility.
        if below_min_size and _codec_is_video_target(codec, target.get("video_codecs", ["h264"])) and not video_ok:
            video_ok = True
            result["video"]["reason"] = f"preservado (abaixo de {min_size_mb} MB)"

        result["video"]["ok"] = video_ok

    # Audio analysis.
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    audio_ok = False
    for s in audio_streams:
        lang = (s.get("tags", {}).get("language") or s.get("language") or "und").lower()
        codec = (s.get("codec_name") or s.get("codec") or "?").lower()
        channels = s.get("channels")
        result["audio"]["streams"].append({"codec": codec, "language": lang, "channels": channels})
        if not audio_ok:
            if lang in target.get("audio_langs", ["por", "eng"]):
                if codec in target.get("audio_codecs", ["aac"]):
                    if target.get("max_channels") and int(channels or 99) <= int(target["max_channels"]):
                        audio_ok = True
                    elif not target.get("max_channels"):
                        audio_ok = True
    # Every track already AAC within the channel limit (e.g. anime with only Japanese audio):
    # converting would only re-encode AAC to AAC, so there is nothing to gain.
    max_ch = int(target.get("max_channels") or 0)
    all_compatible = bool(audio_streams) and all(
        a["codec"] in target.get("audio_codecs", ["aac"]) and (not max_ch or int(a["channels"] or 99) <= max_ch)
        for a in result["audio"]["streams"])
    # One track above the limit is enough: without the audio part SMA copies it as it is (issue #21).
    above_limit = bool(max_ch) and any(int(a["channels"] or 0) > max_ch for a in result["audio"]["streams"])
    result["audio"]["ok"] = (audio_ok or all_compatible) and not above_limit
    if above_limit:
        result["audio"]["reason"] = f"faixa de áudio com mais de {max_ch} canais"
    elif audio_ok:
        result["audio"]["reason"] = "stream AAC compatível encontrada"
    elif all_compatible:
        result["audio"]["reason"] = "todas as faixas já em AAC compatível"
    else:
        result["audio"]["reason"] = "nenhuma faixa de áudio compatível"

    # Subtitle analysis.
    sub_streams = [s for s in streams if s.get("codec_type") == "subtitle"]
    sub_ok = False
    for s in sub_streams:
        lang = (s.get("tags", {}).get("language") or s.get("language") or "und").lower()
        codec = (s.get("codec_name") or s.get("codec") or "?").lower()
        result["subtitle"]["streams"].append({
            "codec": codec, "language": lang, "title": (s.get("tags") or {}).get("title") or "",
            "disposition": {k: v for k, v in (s.get("disposition") or {}).items() if v},
        })
    result["subtitle"]["external"] = _find_external_subtitles(path, target.get("sub_langs", ["por"]))
    _decide_mode(result, target.get("sub_langs", ["por"]), target.get("sub_codecs", ["srt"]))
    return result


ANIME_SUB_LANGS = ["por", "eng", "jpn"]
ANIME_SUB_CODECS = ["ass", "ssa", "srt"]
_CUSTOM_HOOK = SICKBEARD_DIR / "sma-overlay" / "config" / "custom.py"  # versioned source of the SMA hook
_subtitle_rules_module = None


_modes_loaded = None


def _modes_module():
    """sickbeard/modes.py (mode names shared with the runner), loaded by path."""
    global _modes_loaded
    if _modes_loaded is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("mm_modes", SICKBEARD_DIR / "modes.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _modes_loaded = module
    return _modes_loaded


def _subtitle_rules():
    """The SMA custom hook (pure functions), so the analysis keeps the same pt-BR subtitles SMA keeps."""
    global _subtitle_rules_module
    if _subtitle_rules_module is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("mm_custom_subtitle_rules", _CUSTOM_HOOK)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _subtitle_rules_module = module
    return _subtitle_rules_module


def _subs_need_cleanup(streams: list[dict], langs: list[str]) -> bool:
    return _subs_removed(streams, langs) > 0


def _subs_removed(streams: list[dict], langs: list[str]) -> int:
    """How many tracks the subtitle cleanup would remove: a language outside `langs`, or a
    Portuguese track the custom hook drops (SDH, pt-PT, a second full or forced one), or a
    track in a codec ffmpeg cannot read (any language). Tracks without a language are left alone (SMA labels them with the default language)."""
    from types import SimpleNamespace
    rules = _subtitle_rules()
    subs = [SimpleNamespace(index=i, metadata={"language": s.get("language") or "und", "title": s.get("title") or ""},
                            disposition=s.get("disposition") or {}, codec=s.get("codec") or "")
            for i, s in enumerate(streams)]
    kept = rules._kept_subtitle_indexes(SimpleNamespace(subtitle=subs))
    removed = 0
    for s in subs:
        if rules._is_unreadable(s):  # codec ffmpeg does not know: always dropped by the hook
            removed += 1
        elif rules._is_pt(s):
            removed += s.index not in kept
        elif s.metadata["language"] not in langs and s.metadata["language"] != "und":
            removed += 1
    return removed


def _decide_mode(result: dict, sub_langs: list[str], sub_codecs: list[str]) -> None:
    """Set subtitle ok/reason and the recommended mode: the parts that need work (video, audio,
    legendas) joined by "+", all three = full, none = skip."""
    streams = result["subtitle"]["streams"]
    internal_pt = any(s["language"] in sub_langs and _codec_is_subtitle_target(s["codec"], sub_codecs)
                      for s in streams)
    has_pt = internal_pt or bool(result["subtitle"]["external"])
    removed = _subs_removed(streams, sub_langs)
    cleanup = removed > 0
    sub_ok = has_pt and not cleanup
    result["subtitle"]["ok"] = sub_ok
    result["subtitle"]["cleanup"] = cleanup
    result["subtitle"]["removed"] = removed  # for the Acervo's per-file summary
    result["subtitle"]["internal_pt"] = internal_pt
    if not has_pt:
        result["subtitle"]["reason"] = "nenhuma legenda por compatível"
    elif cleanup:
        result["subtitle"]["reason"] = "legendas sobrando (outras línguas, SDH, pt-PT ou duplicadas)"
    else:
        result["subtitle"]["reason"] = "legenda por compatível encontrada"

    needs = [part for part, ok in (("video", result["video"]["ok"]), ("audio", result["audio"]["ok"]),
                                   ("legendas", sub_ok)) if not ok]
    if not needs:
        result["recommended_mode"] = "skip"
        result["skip"] = True
        result["skip_reason"] = "vídeo, áudio e legendas já compatíveis"
    else:
        result["recommended_mode"] = "full" if len(needs) == 3 else "+".join(needs)
        result["skip"] = False
        result["skip_reason"] = None


# ── Folder-driven library scanning helpers ─────────────────────


def _load_ffprobe_cache() -> dict:
    try:
        with FFPROBE_CACHE_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _save_ffprobe_cache(data: dict) -> None:
    with _state_lock:
        temporary = FFPROBE_CACHE_FILE.with_suffix(".json.tmp")
        with temporary.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        temporary.replace(FFPROBE_CACHE_FILE)


def _ffprobe_cache_key(path: Path) -> str:
    try:
        stat = path.stat()
        return f"{path.resolve()}|{stat.st_size}|{stat.st_mtime}"
    except OSError:
        return str(path.resolve())


def _run_ffprobe_cached(path: Path) -> dict:
    cache = _load_ffprobe_cache()
    key = _ffprobe_cache_key(path)
    if key in cache:
        return cache[key]
    result = _run_ffprobe(path)
    cache[key] = result
    _save_ffprobe_cache(cache)
    return result


def _is_anime(video_path: Path) -> bool:
    """Detect anime by folder name keywords or ASS/SSA subtitle presence."""
    path_lower = str(video_path).lower()
    for keyword in ANIME_KEYWORDS:
        if keyword in path_lower:
            return True
    # Internal subtitle streams.
    probe = _run_ffprobe_cached(video_path)
    for stream in probe.get("streams", []):
        if stream.get("codec_type") == "subtitle":
            codec = (stream.get("codec_name") or "").lower()
            if codec in {"ass", "ssa"}:
                return True
    # External subtitle files.
    base = video_path.stem
    for candidate in video_path.parent.iterdir():
        if not candidate.is_file():
            continue
        if candidate.suffix.lower() in {".ass", ".ssa"}:
            name_lower = candidate.name.lower()
            if name_lower.startswith(base.lower() + ".") or name_lower.startswith(base.lower() + "-"):
                return True
    return False


def _tvdb_match_score(name: str, year: str, result: dict) -> tuple[bool, bool, float]:
    """Return (exact, year_match, score) for a TVmaze result."""
    show = result.get("show", {}) if isinstance(result, dict) else {}
    show_name = show.get("name", "")
    exact = _normalize_series_name(show_name) == _normalize_series_name(name)
    premiered = (show.get("premiered") or "")[:4]
    year_match = bool(year and premiered == year)
    score = float(result.get("score", 0)) if isinstance(result, dict) else 0.0
    return exact, year_match, score


def _analyze_file_cached(
    path: Path,
    target: dict,
    min_size_mb: int = 0,
    anime_hint: bool = False,
) -> dict:
    """Analyze a file using cached ffprobe and apply anime detection."""
    result = _analyze_file(path, target, min_size_mb)
    if result.get("skip") and result.get("skip_reason") == "arquivo não encontrado":
        return result

    is_anime = anime_hint or _is_anime(path)
    if is_anime and "streams" in result.get("subtitle", {}) and result["video"].get("codec"):
        # Anime keeps English and Japanese subtitles and ASS (autoProcess.anime.ini).
        _decide_mode(result, ANIME_SUB_LANGS, ANIME_SUB_CODECS)
    if is_anime and result["recommended_mode"] != "skip":
        # Append -anime to the recommended mode so the runner picks the right profile.
        if not result["recommended_mode"].endswith("-anime"):
            result["recommended_mode"] = f"{result['recommended_mode']}-anime"

    # Flag the result so the frontend can show why it was flagged.
    result["is_anime"] = is_anime
    return result


def build_runner_cmd(data: dict) -> list[str]:
    cmd = [str(sys.executable), str(RUNNER_SCRIPT)]

    origin = str(data.get("origin_path", "")).strip()
    if origin:
        cmd.append(f"--origin-path={origin}")

    work = str(data.get("work_dir", "")).strip()
    if work:
        cmd.append(f"--work-dir={work}")

    # Always explicit: the runner otherwise falls back to config.ini, which
    # would let the manual tab's delete_original leak into automatic runs.
    cmd.append("--delete-original" if _bool_param(data.get("delete_original")) else "--no-delete-original")

    mode = str(data.get("mode", "full")).strip()
    cmd.append(f"--mode={mode}")

    platform_target = _modes_module().resolve_platform(str(data.get("platform_target", "auto")))
    cmd.append(f"--platform-target={platform_target}")

    cmd.append("--recursive" if _bool_param(data.get("recursive")) else "--no-recursive")

    tvdbid = str(data.get("tvdbid", "")).strip()
    if tvdbid:
        cmd.append(f"--tvdbid={tvdbid}")

    if str(data.get("media", "")).strip() == "movie":
        cmd.append("--media=movie")
        for key, flag in (("tmdbid", "--tmdbid"), ("movie_title", "--movie-title"), ("movie_year", "--movie-year")):
            value = str(data.get(key) or "").strip()
            if value:
                cmd.append(f"{flag}={value}")

    skip_tag = str(data.get("skip_tag", "")).strip()
    cmd.append(f"--skip-tag={skip_tag}")

    file_list = str(data.get("file_list", "")).strip()
    if file_list:
        cmd.append(f"--file-list={file_list}")
    stop_file = str(data.get("stop_file", "")).strip()
    if stop_file:
        cmd.append(f"--stop-file={stop_file}")

    return cmd


_job_start_lock = threading.Lock()


def _running_job_id() -> str | None:
    for job_id, job in jobs.items():
        if job.get("running"):
            return job_id
    return None


def _busy_response():
    running_id = _running_job_id()
    return jsonify({
        "error": "Já existe uma conversão em andamento. Aguarde terminar ou pare o job atual antes de iniciar outro.",
        "running_job_id": running_id,
    }), 409


def _on_series_event(job: dict, event: dict) -> "threading.Thread | None":
    """Manual jobs that delete the original get their media unmonitored (in background)."""
    if not job.get("manual_unmonitor") or event.get("status", "success") != "success" or not event.get("output"):
        return None
    thread = threading.Thread(target=_queue_manual_unmonitor, args=(dict(event),), daemon=True)
    thread.start()
    return thread


def _start_job(cmd: list[str], cleanup_files: list[str] | None = None, manual_unmonitor: bool = False) -> str | None:
    """Register and start a runner job. Returns None if another job is running.

    Only one conversion may run at a time: concurrent runs share work_dir and
    work_dir/convertidos, so their outputs could be mixed up.
    """
    with _job_start_lock:
        if _running_job_id() is not None or sma_updates.busy():  # no conversion while SMA is updating
            return None
        job_id = str(uuid.uuid4())
        jobs[job_id] = {
            "queue": queue.Queue(),
            "running": True,
            "exit_code": None,
            "process": None,
            "cmd": cmd,
            "start_time": time.time(),
            "end_time": None,
            "current_file": None,
            "progress": None,
            "last_message": None,
            "total_files": 0,
            "successful_files": 0,
            "failed_files": 0,
            "skipped_files": 0,
            "history": [],
            "next_seq": 1,
            "cleanup_files": cleanup_files or [],
            "manual_unmonitor": bool(manual_unmonitor),
        }
        finished = sorted(
            ((key, value) for key, value in jobs.items() if key != job_id and not value.get("running")),
            key=lambda item: item[1].get("start_time") or 0,
            reverse=True,
        )
        for old_id, _old_job in finished[MAX_JOBS - 1:]:
            jobs.pop(old_id, None)
    _save_jobs()

    thread = threading.Thread(target=run_job, args=(job_id, cmd), daemon=True)
    thread.start()
    return job_id


MARKERS = {
    "MM_JOB_TOTAL ": ("job_total", False, "Total de arquivos inválido recebido do runner."),
    "MM_JOB_EVENT ": ("job_event", False, "Contador inválido recebido do runner."),
    "MM_SERIES_EVENT ": ("series_event", True, "Evento de histórico inválido recebido do runner."),
    "MM_STAGE ": ("stage", False, "Etapa inválida recebida do runner."),
}


def _parse_marker(line: str) -> dict | None:
    """Message for a runner MM_* line (None for ordinary log lines)."""
    for prefix, (kind, nested, error) in MARKERS.items():
        if line.startswith(prefix):
            try:
                payload = json.loads(line.removeprefix(prefix))
            except ValueError:
                return {"type": "error", "text": error}
            if nested:
                return {"type": kind, "data": payload}
            if not isinstance(payload, dict):
                return {"type": "error", "text": error}
            msg = {"type": kind, **payload}
            if kind == "stage":
                msg["at"] = time.time()
            return msg
    return None


def _file_name(path) -> str:
    return re.split(r"[\\/]", str(path or ""))[-1]


def _track_message(job: dict, msg: dict, job_id: str) -> None:
    """Update the job's counters/state for one message from the runner."""
    if msg.get("type") == "stage":
        stage = {"stage": msg.get("stage"), "source": msg.get("source"), "at": msg.get("at") or time.time()}
        # the upload runs in a background thread while the next episode downloads/converts: own slot
        job["upload" if stage["stage"] == "upload" else "stage"] = stage
    elif msg.get("type") == "job_total":
        job["total_files"] = int(msg.get("total") or 0)
    elif msg.get("type") == "job_event":
        status = msg.get("status")
        if status == "skipped":
            job["skipped_files"] = job.get("skipped_files", 0) + 1
    elif msg.get("type") == "series_event":
        event = msg.get("data", {})
        job.setdefault("series_events", []).append(dict(event))
        upload = job.get("upload")
        if upload and _file_name(upload.get("source")) == _file_name(event.get("source")):
            job["upload"] = None
        if job.get("total_files"):
            event["total_episodes"] = job["total_files"]
        if event.get("status", "success") == "failed":
            job["failed_files"] = job.get("failed_files", 0) + 1
        else:
            job["successful_files"] = job.get("successful_files", 0) + 1
        _record_episode(event, job_id)
        _on_series_event(job, event)
        _background(_notify_event, dict(event))


# ── Logs por job / por item ─────────────────────────────────────────
JOB_LOG_DIR = WEB_DIR / "logs" / "jobs"
AUTO_LOG_FILE = WEB_DIR / "logs" / "automation.log"
AUTO_LOG_ROTATE = 5 * 1024 * 1024
LOG_SERVE_MAX = 512 * 1024
_LOG_LOCK = threading.Lock()
_JOB_ID_RE = re.compile(r"[A-Za-z0-9_-]{6,64}")


def _append_text(path: Path, line: str, rotate_at: int | None = None) -> None:
    """Append one line; logs never break a conversion, so I/O errors are swallowed."""
    try:
        with _LOG_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            if rotate_at and path.exists() and path.stat().st_size > rotate_at:
                path.replace(path.with_name(path.name + ".1"))
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line.rstrip("\n") + "\n")
    except OSError:
        pass


def _job_log_append(job_id: str, msg: dict) -> None:
    """One line per runner message in logs/jobs/<job_id>.log (progress ticks are skipped)."""
    kind = msg.get("type")
    if kind == "progress" or not _JOB_ID_RE.fullmatch(str(job_id)):
        return
    if kind == "series_event":
        ev = msg.get("data") or {}
        text = f"[resultado] {ev.get('source') or '?'}: {ev.get('status') or 'success'}"
        if ev.get("error"):
            text += f" — {ev['error']}"
        if ev.get("output"):
            text += f" → {ev['output']}"
    elif kind == "stage":
        text = f"[etapa] {msg.get('stage')}: {msg.get('source') or ''}"
    else:
        text = str(msg.get("text") or "")
        if kind == "error":
            text = "[erro] " + text
    _append_text(JOB_LOG_DIR / f"{job_id}.log", f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}")


def _read_log_tail(path: Path) -> dict:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > LOG_SERVE_MAX:
                fh.seek(size - LOG_SERVE_MAX)
            raw = fh.read()
    except OSError:
        return {"found": False, "message": "Log não encontrado (pode ter sido apagado para liberar espaço)."}
    text = raw.decode("utf-8", errors="replace")
    truncated = size > LOG_SERVE_MAX
    if truncated and "\n" in text:
        text = text[text.index("\n") + 1:]  # drop the partial first line
    return {"found": True, "text": text, "truncated": truncated}


@app.route("/api/logs/job/<path:job_id>", methods=["GET"])
def api_job_log(job_id: str):
    if not _JOB_ID_RE.fullmatch(job_id):
        return jsonify({"error": "job inválido"}), 400
    return jsonify(_read_log_tail(JOB_LOG_DIR / f"{job_id}.log"))


def run_job(job_id: str, cmd: list[str]) -> None:
    job = jobs[job_id]
    q: queue.Queue = job["queue"]

    def enqueue(msg: dict) -> None:
        msg["seq"] = job.get("next_seq", 1)
        job["next_seq"] = msg["seq"] + 1
        q.put(msg)
        history = job.setdefault("history", [])
        history.append(msg)
        _job_log_append(job_id, msg)
        if len(history) > MAX_JOB_HISTORY:
            del history[:-MAX_JOB_HISTORY]
        _track_message(job, msg, job_id)
        if msg["seq"] % 50 == 0 or msg.get("type") in {"done", "error", "series_event", "job_total"}:
            _save_jobs()

    enqueue({"type": "cmd", "text": " ".join(shlex.quote(c) for c in cmd)})

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"  # decoded as UTF-8 below (accents in file names)

    try:
        # Start the runner in a new process group so we can terminate the whole
        # tree (including ffmpeg grandchildren) when the user hits Stop.
        if sys.platform == "win32":
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                cwd=str(SICKBEARD_DIR),
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        else:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                cwd=str(SICKBEARD_DIR),
                start_new_session=True,
            )
    except Exception as exc:
        enqueue({"type": "error", "text": f"Failed to start process: {exc}"})
        job["running"] = False
        job["exit_code"] = -1
        return

    job["process"] = proc

    def _is_progress(text: str) -> bool:
        return re.search(r"\b(\d+)%", text) is not None

    def _extract_progress(text: str) -> str | None:
        # Look for any percentage marker, e.g. "Progresso: 45%", "Copiando: 45%"
        match = re.search(r"\b(\d+)%", text)
        return f"{match.group(1)}%" if match else None

    def _extract_current_file(text: str) -> str | None:
        # SMA prints lines like "Arquivo: filename" or "Arquivo: /full/path"
        if "Arquivo:" in text:
            idx = text.find("Arquivo:") + len("Arquivo:")
            return text[idx:].strip()
        # Fallback to the "Iniciando: /path" line
        if "Iniciando:" in text:
            idx = text.find("Iniciando:") + len("Iniciando:")
            return text[idx:].strip()
        return None

    try:
        assert proc.stdout is not None
        pending_progress: str | None = None

        def flush_progress() -> None:
            nonlocal pending_progress
            if pending_progress:
                enqueue({"type": "log", "text": pending_progress})
                pending_progress = None

        for raw_line in proc.stdout:
            line = raw_line.rstrip("\n")
            marker = _parse_marker(line)
            if marker is not None:
                enqueue(marker)
                continue
            # Treat carriage returns like a real terminal: the text after the
            # last \r overwrites whatever came before it on the same line.
            if "\r" in line:
                segments = line.split("\r")
                last_segment = segments[-1]
                if _is_progress(last_segment):
                    if last_segment != pending_progress:
                        pending_progress = last_segment
                        job["progress"] = _extract_progress(last_segment)
                        job["last_message"] = last_segment
                        enqueue({"type": "progress", "text": last_segment})
                else:
                    flush_progress()
                    if last_segment:
                        job["last_message"] = last_segment
                        current_file = _extract_current_file(last_segment)
                        if current_file:
                            job["current_file"] = current_file
                        enqueue({"type": "log", "text": last_segment})
                continue

            line = line.rstrip("\r")
            if _is_progress(line):
                if line != pending_progress:
                    pending_progress = line
                    job["progress"] = _extract_progress(line)
                    job["last_message"] = line
                    enqueue({"type": "progress", "text": line})
            else:
                flush_progress()
                if line:
                    job["last_message"] = line
                    current_file = _extract_current_file(line)
                    if current_file:
                        job["current_file"] = current_file
                    enqueue({"type": "log", "text": line})

        flush_progress()
        exit_code = proc.wait()
        job["exit_code"] = exit_code
        if exit_code == 0:
            enqueue({"type": "done", "text": "Finished successfully."})
        else:
            enqueue({"type": "done", "text": f"Finished with exit code {exit_code}."})
    except Exception as exc:
        enqueue({"type": "error", "text": f"Error while reading output: {exc}"})
        job["exit_code"] = -1
    finally:
        if proc.poll() is None:
            proc.kill()
        job["running"] = False
        job["end_time"] = time.time()
        threading.Thread(target=_notify_job_finished, args=(job,), daemon=True).start()
        for leftover in job.pop("cleanup_files", []) or []:
            try:
                Path(leftover).unlink(missing_ok=True)
            except OSError:
                pass
        _save_jobs()
        q.put({"type": "__done__"})


def sse_stream(job_id: str):
    job = jobs.get(job_id)
    if not job:
        yield "data: {\"type\": \"error\", \"text\": \"Job not found\"}\n\n"
        return

    # Recreate queue if server was restarted and this is a persisted session.
    if job.get("queue") is None:
        job["queue"] = queue.Queue()
        # If the job is already finished, push the done marker so the client closes cleanly.
        if not job.get("running", False):
            job["queue"].put({"type": "__done__"})

    q: queue.Queue = job["queue"]

    # Replay persisted history so a refreshed client sees all previous logs.
    history = list(job.get("history", []))
    replayed_seq = max((msg.get("seq", 0) for msg in history), default=0)
    for msg in history:
        try:
            payload = json.dumps(msg, ensure_ascii=False)
        except Exception:
            payload = json.dumps({"type": "error", "text": str(msg)})
        yield f"data: {payload}\n\n"

    while True:
        try:
            msg = q.get(timeout=0.5)
        except queue.Empty:
            if not job["running"]:
                break
            continue

        if msg.get("type") == "__done__":
            break
        if msg.get("seq", replayed_seq + 1) <= replayed_seq:
            continue

        try:
            payload = json.dumps(msg, ensure_ascii=False)
        except Exception:
            payload = json.dumps({"type": "error", "text": str(msg)})

        yield f"data: {payload}\n\n"


@app.route("/")
def index():
    return render_template("dashboard.html")


@app.route("/api/config", methods=["GET"])
def api_config_get():
    return jsonify(read_config())


@app.route("/api/config", methods=["POST"])
def api_config_post():
    data = request.get_json(silent=True) or {}
    try:
        data = _resolve_tvdb_for_config(data)
    except (HTTPError, URLError, TimeoutError, ValueError):
        pass
    write_config(data)
    saved = read_config()
    expected_tvdbid = str(data.get("tvdbid") or "").strip()
    if expected_tvdbid and saved.get("tvdbid") != expected_tvdbid:
        return jsonify({"ok": False, "error": "O TVDB ID não foi persistido no config.ini."}), 500
    return jsonify({
        "ok": True,
        "config": saved,
        "runner_tvdb_arg": f"--tvdbid={saved['tvdbid']}" if saved.get("tvdbid") else None,
    })


@app.route("/api/tvdb/search", methods=["GET"])
def api_tvdb_search():
    query = request.args.get("q", "").strip()
    year = request.args.get("year", "").strip()
    if len(query) < 2:
        return jsonify({"results": [], "error": "Informe o nome da série."}), 400
    if year and not re.fullmatch(r"\d{4}", year):
        return jsonify({"results": [], "error": "Ano inválido."}), 400
    try:
        results = _search_tvdb(query, year)
    except (HTTPError, URLError, TimeoutError, ValueError) as exc:
        return jsonify({"results": [], "error": f"Falha ao consultar catálogo: {exc}"}), 502
    validated = [item for item in results if item["exact"] and (not year or item["year_match"])]
    auto_match = validated[0] if len(validated) == 1 else None
    return jsonify({"results": results, "auto_match": auto_match, "query": query, "year": year})


@app.route("/api/tvdb/lookup", methods=["GET"])
def api_tvdb_lookup():
    tvdb_id = request.args.get("id", "").strip()
    if not tvdb_id.isdigit():
        return jsonify({"error": "TVDB ID inválido."}), 400
    try:
        show = _tvmaze_get("lookup/shows", {"thetvdb": tvdb_id})
    except HTTPError as exc:
        if exc.code == 404:
            return jsonify({"error": f"TVDB ID {tvdb_id} não encontrado."}), 404
        return jsonify({"error": f"Falha ao consultar catálogo: {exc}"}), 502
    except (URLError, TimeoutError, ValueError) as exc:
        return jsonify({"error": f"Falha ao consultar catálogo: {exc}"}), 502
    if not isinstance(show, dict):
        return jsonify({"error": f"TVDB ID {tvdb_id} não encontrado."}), 404
    premiered = show.get("premiered") or ""
    return jsonify({
        "result": {
            "tvdb_id": tvdb_id,
            "name": show.get("name") or "",
            "year": premiered[:4],
            "status": show.get("status"),
            "network": (show.get("network") or show.get("webChannel") or {}).get("name"),
        }
    })


@app.route("/api/dashboard", methods=["GET"])
def api_dashboard():
    return jsonify(_series_payload())


@app.route("/api/files", methods=["GET"])
def api_files():
    cfg = read_config()
    origin = cfg.get("origin_path", "").strip()
    if not origin:
        return jsonify({"files": []})
    path = Path(origin).expanduser()
    if not path.is_dir():
        return jsonify({"files": []})

    exts = {".mkv", ".mp4", ".avi", ".mov", ".m4v"}
    files = sorted(
        [str(p) for p in path.rglob("*") if p.is_file() and p.suffix.lower() in exts]
    ) if cfg.get("recursive") else sorted(
        [str(p) for p in path.iterdir() if p.is_file() and p.suffix.lower() in exts]
    )
    return jsonify({"files": files})


@app.route("/api/run", methods=["POST"])
def api_run():
    data = request.get_json(silent=True) or {}
    is_movie = str(data.get("media") or "").strip() == "movie"
    if is_movie:
        # movies: the runner takes title/year from the "Title (Year)" folder; no TVDB
        data = {k: v for k, v in data.items() if k not in ("tvdbid", "series_name")}
    else:
        try:
            data = _resolve_tvdb_for_config(data)
        except (HTTPError, URLError, TimeoutError, ValueError) as exc:
            return jsonify({"error": f"Não foi possível consultar o TVDB: {exc}"}), 502
    inferred_name, inferred_year = _infer_series_from_origin(str(data.get("origin_path") or ""))
    effective_name = str(data.get("series_name") or "").strip() or inferred_name
    if not is_movie and effective_name and not str(data.get("tvdbid") or "").strip():
        return jsonify({
            "error": f"Não foi possível validar automaticamente {effective_name} ({inferred_year}). Confirme a série em Buscar TVDB ou informe o TVDB ID antes de executar."
        }), 400
    if _running_job_id() is not None:
        return _busy_response()
    write_config(data)

    cmd = build_runner_cmd(data)
    job_id = _start_job(cmd, manual_unmonitor=_manual_unmonitor_wanted(data))
    if job_id is None:
        return _busy_response()

    return jsonify({
        "job_id": job_id,
        "cmd": cmd,
        "tvdbid": data.get("tvdbid"),
        "series_name": data.get("series_name"),
    })


@app.route("/api/stream/<job_id>")
def api_stream(job_id: str):
    return Response(sse_stream(job_id), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


@app.route("/api/status/<job_id>")
def api_status(job_id: str):
    job = jobs.get(job_id, {})
    return jsonify({
        "running": job.get("running", False),
        "exit_code": job.get("exit_code"),
    })


@app.route("/api/job/<job_id>")
def api_job(job_id: str):
    job = jobs.get(job_id, {})
    start = job.get("start_time")
    elapsed = None
    if start and job.get("running"):
        elapsed = int(time.time() - start)
    return jsonify({
        "running": job.get("running", False),
        "exit_code": job.get("exit_code"),
        "current_file": job.get("current_file"),
        "progress": job.get("progress"),
        "stage": job.get("stage"),
        "upload": job.get("upload"),
        "last_message": job.get("last_message"),
        "elapsed_seconds": elapsed,
        "start_time": start,
        "end_time": job.get("end_time"),
        "total_files": job.get("total_files", 0),
        "successful_files": job.get("successful_files", 0),
        "failed_files": job.get("failed_files", 0),
        "skipped_files": job.get("skipped_files", 0),
        "remaining_files": max(
            job.get("total_files", 0) - job.get("successful_files", 0) - job.get("failed_files", 0) - job.get("skipped_files", 0),
            0,
        ),
    })


@app.route("/api/jobs")
def api_jobs():
    """Return all known jobs (running or finished) for session recovery."""
    result = []
    for job_id, job in jobs.items():
        result.append({
            "job_id": job_id,
            "running": job.get("running", False),
            "exit_code": job.get("exit_code"),
            "start_time": job.get("start_time"),
            "end_time": job.get("end_time"),
            "current_file": job.get("current_file"),
            "progress": job.get("progress"),
            "last_message": job.get("last_message"),
            "history_size": len(job.get("history", [])),
        })
    result.sort(key=lambda j: j.get("start_time") or 0, reverse=True)
    return jsonify({"jobs": result})


def _cmd_mode(cmd: list) -> str | None:
    """The --mode the job's runner was started with (what the panel shows as the job's mode)."""
    for i, arg in enumerate(cmd):
        arg = str(arg)
        if arg.startswith("--mode="):
            return arg[len("--mode="):]
        if arg == "--mode" and i + 1 < len(cmd):
            return str(cmd[i + 1])
    return None


@app.route("/api/active-job")
def api_active_job():
    """Return the single active session (most recent running job, or last finished)."""
    if not jobs:
        return jsonify({"found": False})
    # Prefer currently running jobs, then the most recent one by start time.
    running = [j for j in jobs.values() if j.get("running", False)]
    candidates = running or list(jobs.values())
    job = max(candidates, key=lambda j: j.get("start_time") or 0)
    job_id = job.get("job_id", next((k for k, v in jobs.items() if v is job), None))
    return jsonify({
        "found": True,
        "job_id": job_id,
        "running": job.get("running", False),
        "exit_code": job.get("exit_code"),
        "cmd": job.get("cmd", []),
        "mode": _cmd_mode(job.get("cmd") or []),
        "current_file": job.get("current_file"),
        "progress": job.get("progress"),
        "stage": job.get("stage"),
        "upload": job.get("upload"),
        "last_message": job.get("last_message"),
        "start_time": job.get("start_time"),
        "end_time": job.get("end_time"),
        "total_files": job.get("total_files", 0),
        "successful_files": job.get("successful_files", 0),
        "failed_files": job.get("failed_files", 0),
        "skipped_files": job.get("skipped_files", 0),
        "remaining_files": max(
            job.get("total_files", 0) - job.get("successful_files", 0) - job.get("failed_files", 0) - job.get("skipped_files", 0),
            0,
        ),
    })


@app.route("/api/attach/<job_id>")
def api_attach(job_id: str):
    """Return details for a job so a refreshed client can reconnect."""
    job = jobs.get(job_id)
    if not job:
        return jsonify({"found": False}), 404
    return jsonify({
        "found": True,
        "job_id": job_id,
        "running": job.get("running", False),
        "exit_code": job.get("exit_code"),
        "cmd": job.get("cmd", []),
        "mode": _cmd_mode(job.get("cmd") or []),
        "current_file": job.get("current_file"),
        "progress": job.get("progress"),
        "last_message": job.get("last_message"),
    })


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Kill a process and its descendants cross-platform."""
    if proc.poll() is not None:
        return

    try:
        if sys.platform == "win32":
            # taskkill /T walks the real process tree (runner -> manual.py ->
            # ffmpeg). CTRL_BREAK_EVENT is unreliable when the server has no
            # console (e.g. started hidden by the scheduled task), and
            # proc.kill() alone would leave ffmpeg running as an orphan.
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                check=False,
                capture_output=True,
            )
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        else:
            import signal as _signal

            os.killpg(os.getpgid(proc.pid), _signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(os.getpgid(proc.pid), _signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception:
        # Fallback to the bare process handle.
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass


@app.route("/api/stop/<job_id>", methods=["POST"])
def api_stop(job_id: str):
    """Stop a running conversion job without killing the Flask server."""
    job = jobs.get(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Job not found"}), 404

    proc = job.get("process")
    if proc and proc.poll() is None:
        _kill_process_tree(proc)

    job["running"] = False
    job["exit_code"] = job.get("exit_code") if job.get("exit_code") is not None else -1
    job["end_time"] = time.time()
    q: queue.Queue = job["queue"]
    q.put({"type": "done", "text": "Stopped by user."})
    q.put({"type": "__done__"})
    _save_jobs()
    return jsonify({"ok": True, "stopped": True})


# ── Automação Sonarr (fila de conversão de novidades) ──────────────
# Design: docs/superpowers/specs/2026-12-01-auto-convert-sonarr-design.md

AUTO_QUEUE_FILE = WEB_DIR / "auto_queue.json"
auto_queue = AutoQueue(AUTO_QUEUE_FILE)
auto_queue.load()
_auto_stop = threading.Event()
_auto_worker: AutoWorker | None = None
_auto_log: list[str] = []

AUTO_DEFAULTS = {
    "enabled": False,
    "paused": False,
    "webhook_token": "",
    "window_start": "00:00",
    "window_end": "23:59",
    "settle_minutes": 0,
    "scan_minutes": 2,
    "recheck_minutes": 2,
    "skip_groups": ", ".join(DEFAULT_SKIP_GROUPS),
    "plex_url": "",
    "plex_token": "",
    "platform_target": "",
    "last_history_id": 0,
    "rclone_remote": "",
    "rclone_local_root": "",
    "radarr_enabled": False,
    "radarr_last_history_id": 0,
    "unmonitor_after": True,
}
_AUTO_SECRET_KEYS = ("plex_token", "webhook_token")


def read_automation_config() -> dict:
    cfg = dict(AUTO_DEFAULTS)
    try:
        parser = settings_store.read_ini(CONFIG_INI)  # with the secrets from secrets.ini
    except configparser.Error:
        return cfg
    if not parser.has_section("Automation"):
        return cfg
    sec = parser["Automation"]
    for key, default in AUTO_DEFAULTS.items():
        if key not in sec:
            continue
        if isinstance(default, bool):
            cfg[key] = sec.getboolean(key, fallback=default)
        elif isinstance(default, int):
            try:
                cfg[key] = sec.getint(key, fallback=default)
            except ValueError:
                cfg[key] = default
        else:
            cfg[key] = sec.get(key, fallback=default).strip()
    return cfg


def write_automation_config(updates: dict) -> None:
    rows = []
    for key, value in updates.items():
        if key not in AUTO_DEFAULTS:
            continue
        if isinstance(AUTO_DEFAULTS[key], bool):
            text = "true" if _bool_param(value) else "false"
        elif isinstance(AUTO_DEFAULTS[key], int):
            text = str(int(value or 0))
        else:
            text = str(value or "").strip()
        rows.append(("Automation", key, text))
    if rows:
        write_ini_updates(CONFIG_INI, rows)


def _auto_skip_groups(cfg: dict) -> list[str]:
    """Ignored release groups: the configured list plus our own tag (never convert our own output)."""
    groups = [g.strip() for g in str(cfg.get("skip_groups") or "").split(",") if g.strip()]
    own = read_config()["skip_tag"].lstrip("-")
    if own and own.casefold() not in {g.casefold() for g in groups}:
        groups.append(own)
    return groups


def _auto_platform(cfg: dict, base: dict) -> str:
    """Automation platform: [Automation] platform_target, else [Behavior] platform_target;
    "auto" is detected on this machine (modes.detect_platform, cached)."""
    value = str(cfg.get("platform_target") or base.get("platform_target") or "auto").strip()
    return _modes_module().resolve_platform(value)


def _auto_map_path(path: str) -> str:
    base = read_config()
    return _map_sonarr_path(path, base.get("sonarr_path_root", ""), base.get("local_path_root", ""))


def history_id(key: str) -> int:
    """Last Sonarr/Radarr history id seen (settings_kv; falls back to config.ini the first time)."""
    if store is not None:
        rows = store.query("SELECT value FROM settings_kv WHERE key = ?", (key,))
        if rows:
            try:
                return int(rows[0]["value"])
            except (TypeError, ValueError):
                pass
    return int(read_automation_config().get(key) or 0)


def save_history_id(key: str, value: int) -> None:
    if store is None:
        write_automation_config({key: value})
        return
    with store.write() as conn:
        conn.execute("INSERT INTO settings_kv(key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(int(value))))


def init_store(web_dir: Path = WEB_DIR) -> Store:
    """Open (and on first run migrate) the database; wire the queue and restore jobs.
    Any failure stops the app with exit code 3 so the supervisor retries."""
    global store, auto_queue
    try:
        opened = open_store(web_dir, date.today())
    except Exception as exc:  # noqa: BLE001
        print(f"[store] ERRO: {exc}", flush=True)
        sys.exit(3)
    store = opened
    auto_queue = DbAutoQueue(opened)
    recovered = auto_queue.recover_after_restart()
    if recovered:
        print(f"[store] {recovered} item(ns) 'converting' voltaram para a fila", flush=True)
    _restore_jobs(_load_jobs())
    return opened


def _backup_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            if store is not None:
                made = store.backup_daily(WEB_DIR / "data" / "backups", date.today())
                if made:
                    print(f"[store] backup: {made.name}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[store] backup falhou: {exc}", flush=True)
        stop.wait(6 * 3600)


def _auto_worker_config() -> dict:
    cfg = read_automation_config()
    out = dict(cfg)
    out["last_history_id"] = history_id("last_history_id")
    out["radarr_last_history_id"] = history_id("radarr_last_history_id")
    out["skip_groups"] = _auto_skip_groups(cfg)
    out["paused"] = bool(cfg["paused"]) or not cfg["enabled"]
    return out


def _auto_file_entry(i: dict, cfg: dict):
    """--file-list entry of one queue item. The rclone path goes with every item (not only those the mount
    does not show): the runner also uploads with it when the mount cannot take the result (path too long
    for Windows, write failed). ``reconvert``: a broken tagged output may still show next to the original."""
    remote = i.get("rclone_src") or rclone_remote_path(
        i["local_path"], cfg.get("rclone_local_root", ""), cfg.get("rclone_remote", ""))
    if not remote and not i.get("reconvert"):
        return i["local_path"]
    entry = {"path": i["local_path"]}
    if remote:
        entry["rclone"] = remote
    if i.get("reconvert"):
        entry["reconvert"] = True
    return entry


def _auto_start_job(items: dict | list[dict], mode: str) -> str | None:
    """Start one runner job for one queue item or a batch of the same series."""
    items = [items] if isinstance(items, dict) else list(items)
    item = items[0]
    base = read_config()
    cfg = read_automation_config()
    tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".json", prefix="mm_auto_", delete=False, encoding="utf-8")
    entries = [_auto_file_entry(i, cfg) for i in items]
    json.dump(entries, tmp, ensure_ascii=False)
    tmp.close()
    run_data = {
        "origin_path": "",
        "work_dir": (base.get("auto_work_dir") or base.get("work_dir") or "").strip(),
        "delete_original": False,  # o worker apaga o original só depois de checar o Plex
        "mode": mode,
        "platform_target": _auto_platform(cfg, base),
        "recursive": False,
        "tvdbid": str(item.get("tvdb_id") or "").strip(),
        "skip_tag": base.get("skip_tag", ""),
        "file_list": tmp.name,
        # created by the worker to stop an Acervo batch after the current episode (automation priority)
        "stop_file": tmp.name + ".stop",
    }
    if item_kind(item) == "movie":
        run_data.update(tvdbid="", media="movie", tmdbid=str(item.get("tmdb_id") or ""),
                        movie_title=str(item.get("title") or ""), movie_year=str(item.get("year") or ""))
    if not run_data["work_dir"]:
        Path(tmp.name).unlink(missing_ok=True)
        raise ValueError("work_dir não configurado")
    job_id = _start_job(build_runner_cmd(run_data), cleanup_files=[tmp.name, run_data["stop_file"]])
    if job_id is None:
        Path(tmp.name).unlink(missing_ok=True)
    else:
        _auto_stop_files[job_id] = run_data["stop_file"]
    return job_id


_auto_stop_files: dict[str, str] = {}


def _auto_request_stop(job_id: str) -> bool:
    """Ask a running batch to stop after its current episode (the runner checks --stop-file)."""
    path = _auto_stop_files.get(job_id)
    if not path:
        return False
    Path(path).touch()
    return True


def _auto_job_state(job_id: str) -> dict | None:
    job = jobs.get(job_id)
    if not job:
        return None
    return {
        "running": bool(job.get("running")),
        "exit_code": job.get("exit_code"),
        "series_events": list(job.get("series_events") or []),
    }


def _auto_analyze(path: str) -> dict:
    base = read_config()
    cfg = read_automation_config()
    target = _load_target_profile(_auto_platform(cfg, base))
    if not target:
        raise ValueError("profile alvo não encontrado")
    return _analyze_file_cached(Path(path), target, int(base.get("min_size_mb") or 0))


REMOTE_PROBE_BYTES = 32 * 1024 * 1024


def _auto_analyze_remote(local_path: str, remote: str) -> dict:
    """Analyze a file the mount does not show yet: ffprobe the first 32 MB fetched via rclone,
    with size/bitrate taken from the real size on the Drive."""
    base = read_config()
    cfg = read_automation_config()
    target = _load_target_profile(_auto_platform(cfg, base))
    if not target:
        raise ValueError("profile alvo não encontrado")
    size = rclone_size(remote)
    name = local_path.replace("\\", "/").rsplit("/", 1)[-1] or "sample.mkv"
    with tempfile.TemporaryDirectory(prefix="mm_probe_") as tmp:
        sample = Path(tmp) / name
        rclone_head(remote, str(sample), REMOTE_PROBE_BYTES)
        result = _analyze_file(sample, target, int(base.get("min_size_mb") or 0), size_override=size)
    if result.get("video", {}).get("reason", "").startswith("ffprobe falhou"):
        raise RuntimeError(result["video"]["reason"])
    return result


def _auto_log_line(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    _auto_log.append(line)
    del _auto_log[:-200]
    _append_text(AUTO_LOG_FILE, line, rotate_at=AUTO_LOG_ROTATE)


def _auto_sonarr_request(path: str, params: dict | None = None, method: str = "GET", body: dict | None = None):
    return _sonarr_request(_sonarr_config(read_config()), path, params, method=method, body=body)


def _auto_radarr_request(path: str, params: dict | None = None, method: str = "GET", body: dict | None = None):
    values = settings_store.integration_values(CONFIG_INI, "radarr")
    url, apikey = str(values.get("url") or "").strip(), str(values.get("apikey") or "").strip()
    if not url or not apikey:
        raise ValueError("Radarr não configurado.")
    query = f"?{urlencode(params)}" if params else ""
    headers = {"X-Api-Key": apikey, "User-Agent": "media-manager/1.0"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(f"{url.rstrip('/')}/api/v3/{path}{query}", data=data, headers=headers, method=method)
    with urlopen(req, timeout=15) as response:
        raw = response.read()
        return json.loads(raw.decode("utf-8")) if raw else None


def _local_to_server(path: str) -> str | None:
    """Inverse of _map_sonarr_path: Y:\\N\\Series\\x.mkv -> /m/Series/x.mkv (None if outside local_path_root)."""
    base = read_config()
    server_root = str(base.get("sonarr_path_root") or "").replace("\\", "/").rstrip("/")
    local_root = str(base.get("local_path_root") or "").replace("\\", "/").rstrip("/")
    fwd = str(path or "").replace("\\", "/")
    if not server_root or not local_root or not fwd.casefold().startswith(local_root.casefold() + "/"):
        return None
    return server_root + fwd[len(local_root):]


def _owner_by_path(entries: list, server_path: str) -> dict | None:
    folder = posixpath.dirname(server_path).casefold()
    best = None
    for entry in entries or []:
        root = str(entry.get("path") or "").replace("\\", "/").rstrip("/").casefold()
        if root and (folder == root or folder.startswith(root + "/")):
            if best is None or len(root) > len(str(best.get("path") or "")):
                best = entry
    return best


def _manual_unmonitor_wanted(run_data: dict) -> bool:
    """Only cloud runs (origin_path / file list) put the result next to the original for Sonarr."""
    return _bool_param(run_data.get("delete_original")) and bool(
        str(run_data.get("origin_path") or "").strip() or str(run_data.get("file_list") or "").strip())


def _lookup_by_id(request_fn: Callable, endpoint: str, key: str, value) -> dict | None:
    if not str(value or "").strip():
        return None
    found = request_fn(endpoint, {key: str(value).strip()}) or []
    return found[0] if isinstance(found, list) and found else None


def _queue_manual_unmonitor(event: dict) -> None:
    """A manual run replaced an original: queue a 'done' item so the worker unmonitors it.

    Found by tvdb/tmdb id (the runner reports UNC paths on Windows), else by path."""
    try:
        if event.get("status", "success") != "success" or not event.get("output"):
            return
        if not read_automation_config()["unmonitor_after"]:
            return
        server_path = _local_to_server(event["output"]) or ""
        now = time.time()
        if event.get("kind") == "movie":
            movie = _lookup_by_id(_auto_radarr_request, "movie", "tmdbId", event.get("tmdb_id"))
            if not movie and server_path:
                movie = _owner_by_path(_auto_radarr_request("movie"), server_path)
            if not movie:
                _auto_log_line(f"[manual] Desmonitorar: filme não encontrado no Radarr: {event['output']}")
                return
            item = new_movie_item(movie_id=movie["id"], tmdb_id=movie.get("tmdbId"), imdb_id=movie.get("imdbId"),
                                  title=movie.get("title", ""), year=movie.get("year"), movie_file_id=None,
                                  server_path=server_path, local_path=str(event.get("source") or ""),
                                  release_group=None, now=now, settle_minutes=0)
            radarr_rescan(_auto_radarr_request, movie["id"])
        else:
            series = _lookup_by_id(_auto_sonarr_request, "series", "tvdbId", event.get("tvdb_id"))
            if not series and server_path:
                series = _owner_by_path(_auto_sonarr_request("series"), server_path)
            if not series:
                _auto_log_line(f"[manual] Desmonitorar: série não encontrada no Sonarr: {event['output']}")
                return
            item = new_item(series_id=series["id"], tvdb_id=series.get("tvdbId"), series_title=series.get("title", ""),
                            season=int(event.get("season") or 0), episode=int(event.get("episode") or 0),
                            episode_file_id=None, sonarr_path=server_path, local_path=str(event.get("source") or ""),
                            release_group=None, now=now, settle_minutes=0)
            sonarr_rescan(_auto_sonarr_request, series["id"])
        item.update(status="done", source="manual", output=event["output"], finished_at=now,
                    unmonitor="pending", unmonitor_after=now + UNMONITOR_FIRST_DELAY, unmonitor_attempts=0)
        auto_queue.add([item])
    except Exception as exc:  # noqa: BLE001 - never break the job stream
        _auto_log_line(f"[manual] Desmonitorar falhou: {exc}")


def _auto_unmonitor(item: dict) -> str:
    expected = ntpath.basename(str(item.get("output") or "").replace("/", "\\"))
    tag = read_config()["skip_tag"]
    if item_kind(item) == "movie":
        return unmonitor_movie(_auto_radarr_request, int(item["movie_id"]), expected, tag=tag)
    return unmonitor_episode(_auto_sonarr_request, int(item["series_id"]), int(item.get("season") or 0),
                             int(item.get("episode") or 0), expected, tag=tag)


def instance_name() -> str:
    name = str(settings_store.read_ini(CONFIG_INI).get("Instance", "name", fallback="") or "").strip()
    return name or socket.gethostname()


def telegram_config() -> TelegramConfig:
    parser = settings_store.read_ini(CONFIG_INI)
    get = lambda key: str(parser.get("Telegram", key, fallback="") or "").strip()  # noqa: E731
    return TelegramConfig(enabled=get("enabled").lower() in ("1", "true", "yes", "on"), bot_token=get("bot_token"),
                          chat_id=get("chat_id"), topic_id=get("topic_id"), failure_chat_id=get("failure_chat_id"),
                          instance=instance_name())


def _event_label(event: dict) -> str:
    if event.get("kind") == "movie":
        year = f" ({event['year']})" if event.get("year") else ""
        return f"{event.get('title') or event.get('series') or '?'}{year}"
    return f"{event.get('series') or '?'} S{int(event.get('season') or 0):02d}E{int(event.get('episode') or 0):02d}"


def _poster_for(events: list[dict]) -> bytes | None:
    """Poster from Sonarr/Radarr for the first event (best effort)."""
    try:
        first = events[0]
        if first.get("kind") == "movie" and first.get("tmdb_id"):
            found = _auto_radarr_request("movie", {"tmdbId": first["tmdb_id"]}) or []
        elif first.get("tvdb_id"):
            found = _auto_sonarr_request("series", {"tvdbId": first["tvdb_id"]}) or []
        else:
            return None
        images = (found[0] if isinstance(found, list) and found else found or {}).get("images") or []
        url = next((i.get("remoteUrl") for i in images if i.get("coverType") == "poster" and i.get("remoteUrl")), None)
        if not url:
            return None
        with urlopen(Request(url, headers={"User-Agent": "media-manager/1.0"}), timeout=15,
                     context=notify_ssl_context()) as resp:
            data = resp.read(10 * 1024 * 1024 + 1)
        return data if len(data) <= 10 * 1024 * 1024 else None
    except Exception:  # noqa: BLE001
        return None


def _background(fn, *args) -> None:
    threading.Thread(target=fn, args=args, daemon=True).start()


def _notify_event(event: dict) -> None:
    """One message per episode/movie as soon as the runner reports it (batches take hours)."""
    try:
        cfg = telegram_config()
        if not cfg.enabled:
            return
        if event.get("status") == "failed":
            notify_send(cfg, format_failure(_event_label(event), "conversão", event.get("error") or ""), failure=True)
        elif event.get("status", "success") == "success" and event.get("output"):
            notify_send(cfg, format_job_done([event]), photo=_poster_for([event]))
    except Exception as exc:  # noqa: BLE001
        print(f"[notify] falhou: {exc}", flush=True)


def _notify_job_finished(job: dict) -> None:
    """Episodes were already notified one by one; only a job that died without events is reported here."""
    try:
        cfg = telegram_config()
        if not cfg.enabled:
            return
        events = list(job.get("series_events") or [])
        if not events and job.get("exit_code") not in (0, None):
            lines = [m.get("text", "") for m in job.get("history") or [] if m.get("type") in ("log", "error")][-3:]
            detail = "\n".join(lines) or f"exit={job.get('exit_code')}"
            notify_send(cfg, format_failure("job", "execução", detail), failure=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[notify] falhou: {exc}", flush=True)


def _auto_plex() -> tuple[str, str]:
    cfg = read_automation_config()
    return cfg["plex_url"], cfg["plex_token"]


def _build_auto_worker() -> AutoWorker:
    deps = WorkerDeps(
        get_config=_auto_worker_config,
        running_job_id=_running_job_id,
        analyze=_auto_analyze,
        start_job=_auto_start_job,
        job_state=_auto_job_state,
        plex_sessions=lambda: plex_sessions(*_auto_plex()),
        delete_file=lambda p: Path(p).unlink(missing_ok=True),
        sonarr_rescan=lambda sid: sonarr_rescan(_auto_sonarr_request, sid),
        plex_refresh=lambda folder: plex_refresh(*_auto_plex(), folder),
        log=_auto_log_line,
        save_history_id=lambda v: save_history_id("last_history_id", v),
        sonarr_request=_auto_sonarr_request,
        map_path=_auto_map_path,
        remote_exists=rclone_exists,
        analyze_remote=_auto_analyze_remote,
        remote_size=rclone_size,
        remote_delete=rclone_delete,
        radarr_request=_auto_radarr_request,
        radarr_rescan=lambda mid: radarr_rescan(_auto_radarr_request, mid),
        save_radarr_history_id=lambda v: save_history_id("radarr_last_history_id", v),
        unmonitor=_auto_unmonitor,
        request_stop=_auto_request_stop,
        notify=lambda kind, data: notify_send(telegram_config(), format_warning(data.get("text", "")), failure=True),
    )
    return AutoWorker(auto_queue, deps)


def start_automation_worker() -> None:
    global _auto_worker
    if _auto_worker is not None:
        return
    if not read_automation_config()["webhook_token"]:
        write_automation_config({"webhook_token": secrets.token_urlsafe(16)})
    _auto_worker = _build_auto_worker()
    threading.Thread(target=_auto_worker.run_forever, args=(_auto_stop,), daemon=True, name="auto-worker").start()


def _mask(value: str) -> str:
    value = str(value or "")
    return ("****" + value[-4:]) if value else ""


@app.route("/api/auto/sonarr", methods=["POST"])
def api_auto_sonarr_webhook():
    cfg = read_automation_config()
    # Token na query (?token=) ou Basic auth (Sonarr: campos Username/Password do webhook).
    token = request.args.get("token", "")
    if not token and request.authorization is not None:
        token = request.authorization.password or ""
    if not cfg["webhook_token"] or not hmac.compare_digest(token, cfg["webhook_token"]):
        return jsonify({"error": "token inválido"}), 403
    payload = request.get_json(silent=True) or {}
    if payload.get("eventType") == "Test":
        return jsonify({"queued": 0, "test": True})
    if not cfg["enabled"]:
        return jsonify({"queued": 0, "disabled": True})
    items = items_from_webhook(payload, _auto_map_path, time.time(), int(cfg["settle_minutes"]))
    queued = auto_queue.add(items)
    for it in items[:queued]:
        _auto_log_line(f"[auto] Na fila (webhook): {it['series_title']} S{it['season']:02d}E{it['episode']:02d}")
    return jsonify({"queued": queued})


@app.route("/api/auto/radarr", methods=["POST"])
def api_auto_radarr_webhook():
    cfg = read_automation_config()
    token = request.args.get("token", "")
    if not token and request.authorization is not None:
        token = request.authorization.password or ""
    if not cfg["webhook_token"] or not hmac.compare_digest(token, cfg["webhook_token"]):
        return jsonify({"error": "token inválido"}), 403
    payload = request.get_json(silent=True) or {}
    if payload.get("eventType") == "Test":
        return jsonify({"queued": 0, "test": True})
    if not cfg["enabled"] or not cfg["radarr_enabled"]:
        return jsonify({"queued": 0, "disabled": True})
    items = items_from_radarr_webhook(payload, _auto_map_path, time.time(), int(cfg["settle_minutes"]))
    queued = auto_queue.add(items)
    for it in items[:queued]:
        _auto_log_line(f"[auto] Na fila (webhook Radarr): {item_label(it)}")
    return jsonify({"queued": queued})


def _batch_stage(item: dict, job: dict) -> str:
    """Where a converting item is in its job: the episode the runner is on now (its stage:
    download/convert/validate), the one being uploaded in background ("upload"), "waiting"
    for its turn (a batch converts one episode at a time), or "finishing" once the runner ended."""
    import unicodedata

    def key(path) -> str:
        return unicodedata.normalize("NFC", _file_name(path)).casefold()

    if job and not job.get("running"):
        return "finishing"  # the runner ended; the worker records the result at its next pass
    name = key(item.get("local_path"))
    stage = job.get("stage") or {}
    upload = job.get("upload") or {}
    on_stage = bool(name) and key(stage.get("source")) == name
    on_upload = bool(name) and key(upload.get("source")) == name
    # the last episode: the stage slot keeps "validate" while the same file uploads; the newest one wins
    if on_stage and on_upload:
        return "upload" if float(upload.get("at") or 0) >= float(stage.get("at") or 0) else str(stage.get("stage") or "convert")
    if on_stage:
        return str(stage.get("stage") or "convert")
    if on_upload:
        return "upload"
    return "waiting"


@app.route("/api/auto/queue", methods=["GET"])
def api_auto_queue():
    cfg = read_automation_config()
    every = auto_queue.all()
    now = time.time()
    positions = queue_positions(every, now, batch_max=AUTO_BATCH_MAX)
    auto_can_start = in_window(datetime.fromtimestamp(now), cfg.get("window_start", ""), cfg.get("window_end", ""))
    held = acervo_blocked(every, auto_can_start=auto_can_start)
    active = active_ids(every)
    # every active item (an old item sent back to the queue, e.g. a reconversion, is still listed) plus the
    # 300 most recent of the rest
    by_new = sorted(every, key=lambda i: float(i.get("created_at") or 0), reverse=True)
    active_items = [i for i in by_new if i.get("status") in ("pending", "converting", "converted")]
    items = active_items + [i for i in by_new if i.get("status") not in ("pending", "converting", "converted")][:300]
    for item in items:
        item["position"] = positions.get(item.get("id"))
        item["category"] = item_category(item)
        item["held"] = held and item["category"] == "acervo" and not jumps_queue(item, active)
        item["resuming"] = item.get("status") == "pending" and is_resuming(item, active)
        if item.get("status") == "converting":
            item["batch_stage"] = _batch_stage(item, jobs.get(item.get("job_id") or "") or {})
    return jsonify({
        "items": items,
        "counts": auto_queue.counts(),
        "paused": cfg["paused"],
        "enabled": cfg["enabled"],
        "log": _auto_log[-50:],
    })


@app.route("/api/auto/queue/<item_id>/log", methods=["GET"])
def api_auto_queue_item_log(item_id: str):
    """Why an item failed while nobody was watching: its error, its job's runner log, and the automation
    log lines that mention it."""
    item = auto_queue.get(item_id)
    if not item:
        return jsonify({"error": "item não encontrado"}), 404
    label = item_label(item)
    name = _file_name(item.get("local_path"))
    tail = _read_log_tail(AUTO_LOG_FILE)
    automation = [ln for ln in (tail.get("text") or "").splitlines()
                  if label in ln or (name and name in ln)][-200:]
    job_id = str(item.get("job_id") or item.get("last_job_id") or "")
    job_log = _read_log_tail(JOB_LOG_DIR / f"{job_id}.log") if _JOB_ID_RE.fullmatch(job_id) else None
    return jsonify({"label": label, "status": item.get("status"), "error": item.get("error"),
                    "note": item.get("note"), "job_id": job_id or None, "job": job_log, "automation": automation})


@app.route("/api/auto/queue/<item_id>/<action>", methods=["POST"])
def api_auto_queue_action(item_id: str, action: str):
    item = auto_queue.get(item_id)
    if not item:
        return jsonify({"error": "item não encontrado"}), 404
    if action == "retry":
        if item["status"] == "converting":
            return jsonify({"error": "item em conversão"}), 409
        auto_queue.update(item_id, status="pending", attempts=0, available_at=time.time(), error=None, note=None,
                          priority_at=None)
    elif action == "reconvert":
        # convert again a file whose converted output was broken (original restored next to it); the runner does
        # not skip it for the old output that a stale mount listing may still show
        if item["status"] == "converting":
            return jsonify({"error": "item em conversão"}), 409
        auto_queue.update(item_id, status="pending", attempts=0, available_at=time.time(), error=None,
                          note="reconversão pedida", reconvert=True, output=None, priority_at=None)
    elif action == "prioritize":
        # to the top of the queue (after what is converting); the last one pushed goes first
        if item["status"] != "pending":
            return jsonify({"error": "só itens pendentes"}), 409
        now = time.time()
        auto_queue.update(item_id, priority_at=now, available_at=min(float(item.get("available_at") or 0), now))
    elif action == "unprioritize":
        auto_queue.update(item_id, priority_at=None)
    elif action == "remove":
        if item["status"] == "converting":
            return jsonify({"error": "item em conversão; pare o job antes"}), 409
        auto_queue.remove(item_id)
    elif action == "force-swap":
        if item["status"] != "converted":
            return jsonify({"error": "só itens aguardando troca"}), 409
        worker = _auto_worker or _build_auto_worker()
        worker.swap(item, time.time(), check_plex=False)
    else:
        return jsonify({"error": "ação inválida"}), 400
    return jsonify({"ok": True})


@app.route("/api/auto/pause", methods=["POST"])
def api_auto_pause():
    data = request.get_json(silent=True) or {}
    write_automation_config({"paused": _bool_param(data.get("paused", True))})
    return jsonify({"ok": True, "paused": read_automation_config()["paused"]})


@app.route("/api/auto/config", methods=["GET"])
def api_auto_config_get():
    cfg = read_automation_config()
    if not cfg["webhook_token"]:
        write_automation_config({"webhook_token": secrets.token_urlsafe(16)})
        cfg = read_automation_config()
    base = read_config()
    out = dict(cfg)
    out["webhook_url"] = f"{request.host_url.rstrip('/')}/api/auto/sonarr?token={cfg['webhook_token']}"
    for key in _AUTO_SECRET_KEYS:
        out[key] = _mask(cfg[key])
    out["sonarr_path_root"] = base.get("sonarr_path_root", "")
    out["local_path_root"] = base.get("local_path_root", "")
    out["effective_platform_target"] = _auto_platform(cfg, base)
    return jsonify(out)


@app.route("/api/auto/config", methods=["POST"])
def api_auto_config_post():
    data = request.get_json(silent=True) or {}
    current = read_automation_config()
    updates = {}
    for key in AUTO_DEFAULTS:
        if key in ("last_history_id",) or key not in data:
            continue
        value = data[key]
        if key in _AUTO_SECRET_KEYS and str(value).startswith("****"):
            continue  # valor mascarado: manter o atual
        updates[key] = value
    if updates:
        write_automation_config(updates)
    if _bool_param(data.get("enabled", current["enabled"])):
        start_automation_worker()
    return jsonify({"ok": True})


@app.route("/api/auto/test", methods=["POST"])
def api_auto_test():
    result = {}
    try:
        status = _auto_sonarr_request("system/status")
        result["sonarr"] = f"ok (v{(status or {}).get('version', '?')})"
    except Exception as exc:  # noqa: BLE001
        result["sonarr"] = f"erro: {exc}"
    url, token = _auto_plex()
    if not url:
        result["plex"] = "não configurado (troca sem checar reprodução)"
    else:
        try:
            plex_sessions(url, token)
            result["plex"] = "ok"
        except Exception as exc:  # noqa: BLE001
            result["plex"] = f"erro: {exc}"
    root = read_config().get("local_path_root", "")
    result["local_path_root"] = "ok" if root and Path(root).is_dir() else f"pasta não acessível: {root or '(vazio)'}"
    return jsonify(result)


# ── Configurações (aba única para config.ini + perfis do conversor) ────────


def _settings_error(exc: Exception):
    return jsonify({"error": str(exc)}), 400


# ── Visão geral e histórico ────────────────────────────────────────

# One media file: movie by tmdb id; episode by series/season/episode, or by source when the runner could not
# read the numbers (S00E00), so unrelated files of a series do not collapse into one.
_FILE_KEY = ("CASE WHEN kind = 'movie' THEN 'm:' || COALESCE(tmdb_id, source, id) "
             "WHEN COALESCE(season, 0) = 0 AND COALESCE(episode, 0) = 0 THEN 'f:' || COALESCE(source, output, id) "
             "ELSE 'e:' || series_key || ':' || season || ':' || episode END")
_LATEST_SUCCESS = (f"SELECT * FROM job_files WHERE id IN (SELECT MAX(id) FROM job_files WHERE status = 'success' "
                   f"GROUP BY {_FILE_KEY})")
# One conversion of one input: the same original converted again counts once, but a later conversion of the
# converted file (e.g. full, then legendas) is a new saving.
_LATEST_CONVERSION = (f"SELECT * FROM job_files WHERE id IN (SELECT MAX(id) FROM job_files WHERE status = 'success' "
                      f"GROUP BY {_FILE_KEY} || ':' || COALESCE(original_bytes, ''))")


def _worker_state(cfg: dict, now: float) -> dict:
    start, end = str(cfg.get("window_start") or ""), str(cfg.get("window_end") or "")
    window = f"{start}–{end}" if start and end else None
    if not cfg.get("enabled"):
        state = "desligado"
    elif cfg.get("paused"):
        state = "pausado"
    elif not in_window(datetime.fromtimestamp(now), start, end):
        state = "fora da janela"
    else:
        state = "ativo"
    return {"state": state, "window": window}


@app.route("/api/overview", methods=["GET"])
def api_overview():
    now = time.time()
    cut = now - 30 * 86400
    kpis = {"saved_bytes": 0, "saved_bytes_30d": 0, "converted": 0, "converted_30d": 0, "failures_30d": 0}
    if store is not None:
        row = store.query(
            f"SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN encoded_at >= ? THEN 1 ELSE 0 END), 0) AS n30 "
            f"FROM ({_LATEST_SUCCESS})", (cut,))[0]
        row.update(store.query(
            f"SELECT COALESCE(SUM(MAX(original_bytes - encoded_bytes, 0)), 0) AS saved, "
            f"COALESCE(SUM(CASE WHEN encoded_at >= ? THEN MAX(original_bytes - encoded_bytes, 0) ELSE 0 END), 0) AS saved30 "
            f"FROM ({_LATEST_CONVERSION})", (cut,))[0])
        failures = store.query("SELECT COUNT(*) AS n FROM job_files WHERE status = 'failed' AND encoded_at >= ?",
                               (cut,))[0]["n"]
        kpis.update(saved_bytes=row["saved"], saved_bytes_30d=row["saved30"], converted=row["n"],
                    converted_30d=row["n30"], failures_30d=failures)
        # per tool: episodes come from Sonarr, movies from Radarr (manual conversions included by kind)
        tool = "CASE WHEN kind = 'movie' THEN 'radarr' ELSE 'sonarr' END"
        by_tool = {t: {"saved_bytes": 0, "saved_bytes_30d": 0, "converted": 0} for t in ("sonarr", "radarr")}
        for r in store.query(f"SELECT {tool} AS t, COUNT(*) AS n FROM ({_LATEST_SUCCESS}) GROUP BY t"):
            by_tool[r["t"]]["converted"] = r["n"]
        for r in store.query(
                f"SELECT {tool} AS t, COALESCE(SUM(MAX(original_bytes - encoded_bytes, 0)), 0) AS saved, "
                f"COALESCE(SUM(CASE WHEN encoded_at >= ? THEN MAX(original_bytes - encoded_bytes, 0) ELSE 0 END), 0) AS saved30 "
                f"FROM ({_LATEST_CONVERSION}) GROUP BY t", (cut,)):
            by_tool[r["t"]].update(saved_bytes=r["saved"], saved_bytes_30d=r["saved30"])
        kpis["by_tool"] = by_tool
    counts = auto_queue.counts() if auto_queue is not None else {}
    kpis["queue"] = sum(int(counts.get(s) or 0) for s in ("pending", "converting", "converted"))
    return jsonify({"instance": instance_name(), "worker": _worker_state(read_automation_config(), now),
                    "kpis": kpis, "active_job": api_active_job().get_json(),
                    "server_time": time.time()})  # the panel measures stage times on the server's clock


def _history_item(row: dict) -> dict:
    for key in ("timings", "validation"):
        try:
            row[key] = json.loads(row[key]) if row.get(key) else None
        except ValueError:
            row[key] = None
    return row


@app.route("/api/history", methods=["GET"])
def api_history():
    try:
        page = max(1, int(request.args.get("page") or 1))
        per_page = min(200, max(1, int(request.args.get("per_page") or 50)))
    except ValueError:
        return jsonify({"error": "página inválida"}), 400
    where, params = [], []
    if request.args.get("kind") in ("episode", "movie"):
        where.append("kind = ?")
        params.append(request.args["kind"])
    if request.args.get("status") in ("success", "failed"):
        where.append("status = ?")
        params.append(request.args["status"])
    text = str(request.args.get("q") or "").strip()
    if text:
        # accents/case ignored (SQLite LIKE only folds ASCII); % and _ typed by the user are literal
        pattern = "%" + re.sub(r"([\\%_])", r"\\\1", store_fold(text)) + "%"
        where.append("(mm_fold(series) LIKE ? ESCAPE '\\' OR mm_fold(title) LIKE ? ESCAPE '\\' "
                     "OR mm_fold(source) LIKE ? ESCAPE '\\')")
        params.extend([pattern] * 3)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    if store is None:
        return jsonify({"items": [], "total": 0, "page": page, "per_page": per_page})
    total = store.query(f"SELECT COUNT(*) AS n FROM job_files {clause}", params)[0]["n"]
    rows = store.query(f"SELECT * FROM job_files {clause} ORDER BY encoded_at DESC, id DESC LIMIT ? OFFSET ?",
                       [*params, per_page, (page - 1) * per_page])
    return jsonify({"items": [_history_item(r) for r in rows], "total": total, "page": page, "per_page": per_page})


@app.route("/api/history/stats", methods=["GET"])
def api_history_stats():
    try:
        days = max(0, int(request.args.get("days") if request.args.get("days") is not None else 30))
    except ValueError:
        days = 30
    if store is None:
        return jsonify({"by_mode": [], "summary": None})
    cut = time.time() - days * 86400 if days else 0  # 0 = whole period
    total = ("COALESCE(json_extract(timings, '$.download'), 0) + COALESCE(json_extract(timings, '$.convert'), 0) + "
             "COALESCE(json_extract(timings, '$.validate'), 0) + COALESCE(json_extract(timings, '$.upload'), 0)")
    rows = store.query(
        f"SELECT COALESCE(mode, '?') AS mode, COUNT(*) AS files, "
        f"CAST(ROUND(AVG(json_extract(timings, '$.convert'))) AS INTEGER) AS avg_convert_s, "
        f"CAST(ROUND(AVG(CASE WHEN timings IS NOT NULL THEN {total} END)) AS INTEGER) AS avg_total_s, "
        f"COALESCE(SUM(MAX(original_bytes - encoded_bytes, 0)), 0) AS saved_bytes "
        f"FROM job_files WHERE status = 'success' AND encoded_at >= ? GROUP BY COALESCE(mode, '?') ORDER BY files DESC",
        (cut,))
    # Same counting as the "Economizado" KPI: one conversion per input. Sizes only from rows that have both.
    summary = store.query(
        f"SELECT COUNT(*) AS files, "
        f"COALESCE(SUM(CASE WHEN original_bytes > 0 AND encoded_bytes > 0 THEN original_bytes END), 0) AS original_bytes, "
        f"COALESCE(SUM(CASE WHEN original_bytes > 0 AND encoded_bytes > 0 THEN encoded_bytes END), 0) AS encoded_bytes "
        f"FROM ({_LATEST_CONVERSION}) WHERE encoded_at >= ?", (cut,))[0]
    summary["saved_bytes"] = summary["original_bytes"] - summary["encoded_bytes"]
    last = store.query("SELECT * FROM job_files WHERE status = 'success' AND encoded_at >= ? "
                       "ORDER BY encoded_at DESC, id DESC LIMIT 1", (cut,))
    summary["last"] = _history_item(last[0]) if last else None
    return jsonify({"by_mode": rows, "summary": summary})


# ── Acervo ─────────────────────────────────────────────────────────

ARR_ERRORS = (HTTPError, URLError, TimeoutError, ValueError, OSError)


def _acervo_request(catalog: str):
    return _auto_radarr_request if catalog == "radarr" else _auto_sonarr_request


def _acervo_local_paths(results: list[dict]) -> None:
    base = read_config()
    root, local = base.get("sonarr_path_root", ""), base.get("local_path_root", "")
    for result in results:
        for entry in result["file_list"]:
            entry["local_path"] = _map_sonarr_path(entry["path"], root, local)


@app.route("/api/acervo/roots", methods=["GET"])
def api_acervo_roots():
    catalog = "radarr" if request.args.get("catalog") == "radarr" else "sonarr"
    try:
        roots = _acervo_request(catalog)("rootfolder") or []
    except ARR_ERRORS as exc:
        return jsonify({"error": f"Falha ao consultar o {catalog.capitalize()}: {exc}"}), 502
    return jsonify({"roots": [{"path": r.get("path"), "free_gb": round(int(r.get("freeSpace") or 0) / acervo.GB, 1)}
                              for r in roots if isinstance(r, dict)]})


def _acervo_search(filters: dict) -> "tuple[int, dict]":
    catalog = filters["catalog"]
    ask = _acervo_request(catalog)
    groups = _auto_skip_groups(read_automation_config())
    errors: list[dict] = []
    try:
        if catalog == "radarr":
            results = acervo.movie_results(ask("movie") or [], filters, groups)
        else:
            series = ask("series") or []
            candidates = acervo.prefilter_series(series, filters)

            def files_of(s):
                try:
                    return s["id"], ask("episodefile", {"seriesId": str(s["id"])}) or [], None
                except ARR_ERRORS as exc:
                    return s["id"], [], f"{exc}"
            files: dict = {}
            with ThreadPoolExecutor(max_workers=4) as pool:
                for sid, found, error in pool.map(files_of, candidates):
                    files[sid] = found
                    if error:
                        title = next((s.get("title") for s in candidates if s["id"] == sid), str(sid))
                        errors.append({"title": title, "error": error})
            results = acervo.series_results(candidates, files, filters, groups)
    except ARR_ERRORS as exc:
        return 502, {"error": f"Falha ao consultar o {catalog.capitalize()}: {exc}"}
    _acervo_local_paths(results)
    return 200, {"results": results, "count": len(results), "errors": errors,
                 "total_gb": round(sum(r["size"] for r in results) / acervo.GB, 2)}


@app.route("/api/acervo/search", methods=["POST"])
def api_acervo_search():
    try:
        filters = acervo.normalize_filters(request.get_json(silent=True) or {})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    code, body = _acervo_search(filters)
    return jsonify(body), code


acervo_search_runs = SearchRuns()


@app.route("/api/acervo/search/start", methods=["POST"])
def api_acervo_search_start():
    try:
        filters = acervo.normalize_filters(request.get_json(silent=True) or {})
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"id": acervo_search_runs.start(lambda: _acervo_search(filters))})


@app.route("/api/acervo/search/run/<run_id>", methods=["GET"])
def api_acervo_search_run(run_id: str):
    state = acervo_search_runs.get(run_id)
    return jsonify(state) if state else (jsonify({"error": "busca não encontrada"}), 404)


acervo_runs = AnalysisRuns()


def _acervo_remote_for(local_path: str) -> str | None:
    cfg = read_automation_config()
    return rclone_remote_path(local_path, cfg.get("rclone_local_root", ""), cfg.get("rclone_remote", ""))


@app.route("/api/acervo/analyze", methods=["POST"])
def api_acervo_analyze():
    files = (request.get_json(silent=True) or {}).get("files")
    if not isinstance(files, list) or not files or not all(isinstance(f, dict) for f in files):
        return jsonify({"error": "Selecione os arquivos para analisar."}), 400
    run_id = acervo_runs.start(files, analyze_local=lambda p: _auto_analyze(p),
                               analyze_remote=lambda p, r: _auto_analyze_remote(p, r),
                               remote_for=_acervo_remote_for)
    return jsonify({"id": run_id})


@app.route("/api/acervo/analyze/<run_id>", methods=["GET"])
def api_acervo_analyze_state(run_id: str):
    state = acervo_runs.get(run_id)
    return jsonify(state) if state else (jsonify({"error": "análise não encontrada"}), 404)


@app.route("/api/acervo/analyze/<run_id>/cancel", methods=["POST"])
def api_acervo_analyze_cancel(run_id: str):
    return jsonify({"ok": True}) if acervo_runs.cancel(run_id) else (jsonify({"error": "análise não encontrada"}), 404)


def _canonical_mode(value) -> str | None:
    """Canonical processing mode (sickbeard/modes.py), or None when it is not one."""
    try:
        return _modes_module().parse_mode(str(value or ""))
    except ValueError:
        return None


def _acervo_episode_numbers(series_ids: set) -> dict:
    """episodeFileId -> (season, lowest episode number) from Sonarr's episode list."""
    numbers: dict = {}
    for sid in series_ids:
        for ep in _auto_sonarr_request("episode", {"seriesId": str(sid)}) or []:
            fid = ep.get("episodeFileId")
            if not fid:
                continue
            key = (int(ep.get("seasonNumber") or 0), int(ep.get("episodeNumber") or 0))
            numbers[fid] = min(numbers.get(fid, key), key)
    return numbers


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@app.route("/api/acervo/enqueue", methods=["POST"])
def api_acervo_enqueue():
    data = request.get_json(silent=True) or {}
    chosen = [i for i in data.get("items") or [] if isinstance(i, dict)
              and _canonical_mode(i.get("mode")) and i.get("path")]
    if not chosen:
        return jsonify({"error": "Nenhum item com modo para converter."}), 400
    ignore_window = _bool_param(data.get("ignore_window", False))
    missing = {_int_or_none(i.get("series_id")) for i in chosen
               if i.get("kind") != "movie" and i.get("episode") in (None, "")}
    try:
        numbers = _acervo_episode_numbers({s for s in missing if s})
    except ARR_ERRORS as exc:
        return jsonify({"error": f"Falha ao consultar o Sonarr: {exc}"}), 502
    base = read_config()
    root, local_root = base.get("sonarr_path_root", ""), base.get("local_path_root", "")
    now = time.time()
    built, unresolved = [], []
    for i in chosen:
        server_path = str(i["path"])
        # local path always derived here: the browser only names the file the *arr knows about
        common = dict(local_path=_map_sonarr_path(server_path, root, local_root), release_group=i.get("release_group"),
                      now=now, settle_minutes=0)
        file_id = _int_or_none(i.get("file_id"))
        if i.get("kind") == "movie":
            item = new_movie_item(movie_id=_int_or_none(i.get("movie_id")), tmdb_id=_int_or_none(i.get("tmdb_id")),
                                  imdb_id=None, title=str(i.get("title") or ""), year=i.get("year"),
                                  movie_file_id=file_id, server_path=server_path, **common)
        else:
            season, episode = _int_or_none(i.get("season")), _int_or_none(i.get("episode"))
            if episode is None:
                season, episode = numbers.get(file_id, (season, None))
            if episode is None:
                # Sonarr links no episode to this file: queuing it as E00 would collide and break unmonitor
                unresolved.append({"title": str(i.get("title") or ""), "path": server_path})
                continue
            item = new_item(series_id=_int_or_none(i.get("series_id")), tvdb_id=_int_or_none(i.get("tvdb_id")),
                            series_title=str(i.get("title") or ""), season=int(season or 0), episode=episode,
                            episode_file_id=file_id, sonarr_path=server_path, **common)
        item.update(source="acervo", forced_mode=_canonical_mode(i["mode"]), ignore_window=ignore_window,
                    forced_size=_int_or_none(i.get("size")))
        built.append(item)
    added = auto_queue.add(built) if built else 0
    _auto_log_line(f"[acervo] {added} item(ns) enviados para a fila"
                   + (f"; {len(unresolved)} sem número de episódio no Sonarr" if unresolved else ""))
    return jsonify({"added": added, "skipped_existing": len(built) - added, "unresolved": unresolved})


@app.route("/api/acervo/searches", methods=["GET"])
def api_acervo_searches():
    rows = store.query("SELECT id, name, created_at, filters FROM acervo_searches ORDER BY created_at DESC") \
        if store is not None else []
    for row in rows:
        row["filters"] = json.loads(row["filters"] or "{}")
    return jsonify({"searches": rows})


@app.route("/api/acervo/searches", methods=["POST"])
def api_acervo_search_save():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Informe um nome para a busca."}), 400
    if store is None:
        return jsonify({"error": "banco indisponível"}), 503
    search_id = uuid.uuid4().hex
    with store.write() as conn:
        conn.execute("INSERT INTO acervo_searches(id, name, created_at, filters) VALUES (?, ?, ?, ?)",
                     (search_id, name, time.time(), json.dumps(data.get("filters") or {}, ensure_ascii=False)))
    return jsonify({"id": search_id})


@app.route("/api/acervo/searches/<search_id>", methods=["DELETE"])
def api_acervo_search_delete(search_id: str):
    if store is None:
        return jsonify({"error": "banco indisponível"}), 503
    with store.write() as conn:
        removed = conn.execute("DELETE FROM acervo_searches WHERE id = ?", (search_id,)).rowcount
    return (jsonify({"ok": True}), 200) if removed else (jsonify({"error": "busca não encontrada"}), 404)


@app.route("/api/settings", methods=["GET"])
def api_settings_get():
    cfg = read_automation_config()
    if not cfg["webhook_token"]:
        write_automation_config({"webhook_token": secrets.token_urlsafe(16)})
        cfg = read_automation_config()
    return jsonify({
        "groups": {name: settings_store.read_group(CONFIG_INI, name) for name in settings_store.GROUPS},
        "integrations": settings_store.read_integrations(CONFIG_INI),
        "webhook": {
            "url": f"{request.host_url.rstrip('/')}/api/auto/sonarr",
            "radarr_url": f"{request.host_url.rstrip('/')}/api/auto/radarr",
            "username": "sonarr",
            "token": settings_store.mask(cfg["webhook_token"]),
        },
    })


@app.route("/api/sma/status")
def api_sma_status():
    return jsonify(sma_updates.snapshot())


@app.route("/api/sma/check", methods=["POST"])
def api_sma_check():
    sma_updates.check_async()
    return jsonify({"ok": True})


@app.route("/api/sma/update", methods=["POST"])
def api_sma_update():
    def no_job_running() -> bool:
        return _running_job_id() is None

    with _job_start_lock:
        error = sma_updates.start_update(no_job_running)
    if error:
        return jsonify({"error": error}), 409
    return jsonify({"ok": True})


def _profile_check_module():
    """sickbeard/profile_check.py (checkup dos perfis contra sma-h264/padrao.ini, #8), lido a
    cada chamada para valer logo depois de um deploy."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("mm_profile_check", SICKBEARD_DIR / "profile_check.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # @dataclass procura o módulo em sys.modules (#9)
    spec.loader.exec_module(module)
    return module


def _profiles_snapshot(pc) -> dict:
    result = pc.check_dir(PROFILES_DIR)
    return {"ok": not result, "profiles": {name: [d.describe() for d in divs] for name, divs in result.items()}}


@app.route("/api/profiles/check")
def api_profiles_check():
    try:
        return jsonify(_profiles_snapshot(_profile_check_module()))
    except Exception as exc:  # padrão ausente ou ilegível: avisa em vez de quebrar o painel
        return jsonify({"ok": False, "error": str(exc), "profiles": {}})


@app.route("/api/profiles/fix", methods=["POST"])
def api_profiles_fix():
    pc = _profile_check_module()
    backups = []
    for name, divs in pc.check_dir(PROFILES_DIR).items():
        backups.append(str(pc.fix_profile(PROFILES_DIR / name, divs)))
    snap = _profiles_snapshot(pc)
    snap["backups"] = backups
    return jsonify(snap)


@app.route("/api/instance")
def api_instance():
    return jsonify({"name": instance_name()})


@app.route("/api/settings/telegram/test", methods=["POST"])
def api_settings_telegram_test():
    cfg = telegram_config()
    if not cfg.bot_token or not cfg.chat_id:
        return jsonify({"ok": False, "detail": "Preencha o token do bot e o chat das conclusões."})
    cfg.enabled = True
    ok = notify_send(cfg, "Teste do Lapida: conclusões chegam aqui.")
    detail = "Enviado para o chat das conclusões." if ok else "Falhou no chat das conclusões."
    if cfg.failure_chat_id:
        ok_fail = notify_send(cfg, "Teste do Lapida: falhas chegam aqui.", failure=True)
        ok = ok and ok_fail
        detail += " Chat das falhas: " + ("enviado." if ok_fail else "falhou.")
    return jsonify({"ok": ok, "detail": detail})


@app.route("/api/settings/group/<group>", methods=["POST"])
def api_settings_group(group: str):
    data = request.get_json(silent=True) or {}
    try:
        settings_store.write_group(CONFIG_INI, group, data)
    except (ValueError, KeyError) as exc:
        return _settings_error(exc)
    if group == "automation" and read_automation_config()["enabled"]:
        start_automation_worker()
    return jsonify({"ok": True, "values": settings_store.read_group(CONFIG_INI, group)["values"]})


@app.route("/api/settings/integration/<name>", methods=["POST"])
def api_settings_integration(name: str):
    data = request.get_json(silent=True) or {}
    try:
        settings_store.write_integration(CONFIG_INI, name, data)
    except (ValueError, KeyError) as exc:
        return _settings_error(exc)
    return jsonify({
        "ok": True,
        "values": settings_store.read_integrations(CONFIG_INI)[name],
    })


def _http_json(url: str, headers: dict | None = None, data: bytes | None = None, timeout: int = 10):
    req = Request(url, data=data, headers={"User-Agent": "media-manager/1.0", **(headers or {})})
    with urlopen(req, timeout=timeout) as resp:
        return resp.read()


@app.route("/api/settings/integration/<name>/test", methods=["POST"])
def api_settings_integration_test(name: str):
    try:
        values = settings_store.integration_values(CONFIG_INI, name)
    except ValueError as exc:
        return _settings_error(exc)
    url = values.get("url", "").rstrip("/")
    if not url:
        return jsonify({"ok": False, "message": "URL não configurada"})
    try:
        if name in ("sonarr", "radarr"):
            raw = _http_json(f"{url}/api/v3/system/status", {"X-Api-Key": values.get("apikey", "")})
            version = json.loads(raw.decode("utf-8")).get("version", "?")
            message = f"ok (v{version})"
        elif name == "plex":
            plex_sessions(url, values.get("token", ""))
            message = "ok"
        else:
            body = urlencode({"username": values.get("username", ""), "password": values.get("password", "")}).encode()
            raw = _http_json(f"{url}/api/v2/auth/login", {"Referer": url}, data=body)
            if raw.decode("utf-8", "replace").strip() != "Ok.":
                return jsonify({"ok": False, "message": "usuário ou senha recusados"})
            message = "ok"
    except HTTPError as exc:
        return jsonify({"ok": False, "message": f"HTTP {exc.code} (verifique a chave/token)"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "message": f"erro: {exc}"})
    return jsonify({"ok": True, "message": message})


@app.route("/api/settings/webhook-token", methods=["POST"])
def api_settings_webhook_token():
    token = secrets.token_urlsafe(16)
    write_automation_config({"webhook_token": token})
    # Única resposta em que o token aparece inteiro: o usuário cola no Sonarr.
    return jsonify({"ok": True, "webhook_token": token})


@app.route("/api/settings/profiles", methods=["GET"])
def api_settings_profiles():
    return jsonify({"profiles": settings_store.list_profiles(PROFILES_DIR)})


@app.route("/api/settings/profiles/<path:name>", methods=["GET", "POST"])
def api_settings_profile(name: str):
    try:
        if request.method == "GET":
            return jsonify({"profile": name, "sections": settings_store.read_profile(PROFILES_DIR, name)})
        data = request.get_json(silent=True) or {}
        settings_store.write_profile_value(
            PROFILES_DIR, name, str(data.get("section", "")), str(data.get("key", "")), data.get("value"),
        )
        return jsonify({"ok": True})
    except (ValueError, KeyError) as exc:
        return _settings_error(exc)


def _shutdown_handler(signum: int, frame) -> None:
    """Kill any running conversion subprocesses when the server is interrupted."""
    for job in jobs.values():
        proc = job.get("process")
        if proc and proc.poll() is None:
            _kill_process_tree(proc)
    sys.exit(0)


if __name__ == "__main__":
    # 0.0.0.0 makes it reachable from the local network.
    # Use debug=False for normal usage; set FLASK_DEBUG=1 if you need debug mode.
    import signal

    for line in settings_store.migrate_secrets(CONFIG_INI, SECRETS_INI, PROFILES_DIR):
        print(f"[secrets] {line}", flush=True)
    init_store()
    threading.Thread(target=_backup_loop, args=(_auto_stop,), daemon=True, name="store-backup").start()
    threading.Thread(target=sma_updates.loop, args=(_auto_stop,), daemon=True, name="sma-updates").start()
    start_automation_worker()
    signal.signal(signal.SIGINT, _shutdown_handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _shutdown_handler)

    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
