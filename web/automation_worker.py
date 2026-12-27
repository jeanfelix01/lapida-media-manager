"""Background worker for the Sonarr automatic conversion queue.

Network clients (Plex/Sonarr) live here; queue rules live in automation.py.
All side effects go through WorkerDeps so the worker can be tested offline.
"""
from __future__ import annotations

import json
import os
import posixpath
import subprocess
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Callable
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from automation import (
    AutoQueue,
    _norm_path,
    acervo_blocked,
    by_priority,
    episode_is_playing,
    in_window,
    is_optimized_release,
    is_prioritized,
    jumps_queue,
    item_category,
    item_kind,
    item_label,
    movie_is_playing,
    new_item,
    new_movie_item,
    rclone_remote_path,
)

TICK_SECONDS = 30
SWAP_RETRY_SECONDS = 5 * 60
MISSING_GIVE_UP_SECONDS = 24 * 60 * 60
CONVERSION_RETRY_SECONDS = 10 * 60
MAX_ATTEMPTS = 1  # a failed conversion stays failed (a retry blocks other media; analyse by hand)
BATCH_MAX = 12  # episodes of the same series converted in one job (next one downloads while this one encodes)
HISTORY_PAGE_SIZE = 50
HISTORY_MAX_PAGES = 20
UNMONITOR_FIRST_DELAY = 60
UNMONITOR_RETRY_SECONDS = 120
UNMONITOR_MAX_ATTEMPTS = 10


# ── Plex / Sonarr clients ─────────────────────────────────────────


def _plex_get(url: str, token: str, path: str, params: dict | None = None) -> dict:
    query = f"?{urlencode(params)}" if params else ""
    req = Request(
        f"{url.rstrip('/')}{path}{query}",
        headers={"X-Plex-Token": token, "Accept": "application/json", "User-Agent": "media-manager/1.0"},
    )
    with urlopen(req, timeout=15) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8")) if raw else {}


def plex_sessions(url: str, token: str) -> list[dict]:
    """Currently playing items, normalized for automation.episode_is_playing. Raises on network errors."""
    data = _plex_get(url, token, "/status/sessions")
    out = []
    for m in (data.get("MediaContainer") or {}).get("Metadata") or []:
        file = None
        try:
            file = m["Media"][0]["Part"][0]["file"]
        except (KeyError, IndexError, TypeError):
            pass
        out.append({
            "type": m.get("type"),
            "title": m.get("title"),
            "year": m.get("year"),
            "grandparentTitle": m.get("grandparentTitle"),
            "parentIndex": m.get("parentIndex"),
            "index": m.get("index"),
            "file": file,
        })
    return out


def plex_refresh(url: str, token: str, folder: str) -> None:
    """Refresh only the library section folder that contains `folder` (Plex-side path)."""
    data = _plex_get(url, token, "/library/sections")
    folder_norm = folder.replace("\\", "/").rstrip("/")
    for section in (data.get("MediaContainer") or {}).get("Directory") or []:
        for loc in section.get("Location") or []:
            root = str(loc.get("path") or "").replace("\\", "/").rstrip("/")
            if root and (folder_norm == root or folder_norm.startswith(root + "/")):
                _plex_get(url, token, f"/library/sections/{section.get('key')}/refresh", {"path": folder})
                return
    raise ValueError(f"nenhuma biblioteca do Plex contem {folder}")


def sonarr_rescan(sonarr_request: Callable, series_id: int) -> None:
    sonarr_request("command", method="POST", body={"name": "RescanSeries", "seriesId": int(series_id)})


def arr_current_file(item: dict, sonarr_request: Callable, radarr_request: "Callable | None") -> dict | None:
    """The file Radarr/Sonarr has now for the item's movie/episode ({"id", "path", ...}); None if it has none."""
    if item_kind(item) == "movie":
        if not item.get("movie_id") or not radarr_request:
            return None
        current = (radarr_request(f"movie/{item['movie_id']}") or {}).get("movieFile")
    else:
        if not item.get("series_id"):
            return None
        wanted = (int(item.get("season") or 0), int(item.get("episode") or 0))
        episode = next((e for e in sonarr_request("episode", {"seriesId": item["series_id"]}) or []
                        if (e.get("seasonNumber"), e.get("episodeNumber")) == wanted), None)
        if not episode or not episode.get("episodeFileId"):
            return None
        current = sonarr_request(f"episodefile/{episode['episodeFileId']}")
    return current if current and current.get("path") else None


def _history_records(request: Callable, since_id: int, extra_params: dict) -> tuple[list[dict], int]:
    """New downloadFolderImported records (oldest first, deduplicated) and the highest id seen.

    Pages back until it reaches since_id. With since_id <= 0 only the baseline id is
    returned (no records), so the first scan never queues the whole history.
    """
    records: list[dict] = []
    for page in range(1, HISTORY_MAX_PAGES + 1):
        data = request("history", params={
            "eventType": 3,  # downloadFolderImported (Sonarr and Radarr)
            "sortKey": "id",
            "sortDirection": "descending",
            "page": page,
            "pageSize": HISTORY_PAGE_SIZE,
            **extra_params,
        })
        page_records = data.get("records", []) if isinstance(data, dict) else (data or [])
        records.extend(page_records)
        if (since_id <= 0 or not isinstance(data, dict) or len(page_records) < HISTORY_PAGE_SIZE
                or min(int(r.get("id") or 0) for r in page_records) <= since_id):
            break
    max_id = max([since_id] + [int(r.get("id") or 0) for r in records])
    if since_id <= 0:
        return [], max_id
    out, seen = [], set()
    for r in sorted(records, key=lambda r: int(r.get("id") or 0)):
        rid = int(r.get("id") or 0)
        if rid <= since_id or rid in seen:
            continue
        seen.add(rid)
        out.append(r)
    return out, max_id


def radarr_history_items(
    radarr_request: Callable,
    since_id: int,
    path_mapper: Callable[[str], str],
    now: float,
    settle_minutes: int,
) -> tuple[list[dict], int]:
    """Radarr imports newer than since_id, as movie queue items."""
    records, max_id = _history_records(radarr_request, since_id, {"includeMovie": "true"})
    items = []
    for r in records:
        rdata = r.get("data") or {}
        path = str(rdata.get("importedPath") or "").strip()
        if not path:
            continue
        movie = r.get("movie") or {}
        items.append(new_movie_item(
            movie_id=movie.get("id") or r.get("movieId"),
            tmdb_id=movie.get("tmdbId"),
            imdb_id=movie.get("imdbId"),
            title=str(movie.get("title") or ""),
            year=movie.get("year"),
            movie_file_id=r.get("movieFileId"),
            server_path=path,
            local_path=path_mapper(path),
            release_group=rdata.get("releaseGroup"),
            now=now,
            settle_minutes=settle_minutes,
        ))
    return items, max_id


def radarr_rescan(radarr_request: Callable, movie_id: int) -> None:
    radarr_request("command", method="POST", body={"name": "RescanMovie", "movieIds": [int(movie_id)]})


def sonarr_history_items(
    sonarr_request: Callable,
    since_id: int,
    path_mapper: Callable[[str], str],
    now: float,
    settle_minutes: int,
) -> tuple[list[dict], int]:
    """Imports newer than since_id. With since_id == 0 only the baseline id is returned.

    Pages back until it reaches since_id, so a big season pack imported between two
    scans (more than one page of imports) is not cut off.
    """
    records, max_id = _history_records(sonarr_request, since_id,
                                       {"includeSeries": "true", "includeEpisode": "true"})
    items = []
    for r in records:
        rdata = r.get("data") or {}
        path = str(rdata.get("importedPath") or "").strip()
        if not path:
            continue
        series = r.get("series") or {}
        ep = r.get("episode") or {}
        items.append(new_item(
            series_id=series.get("id") or r.get("seriesId"),
            tvdb_id=series.get("tvdbId"),
            series_title=str(series.get("title") or ""),
            season=ep.get("seasonNumber") or 0,
            episode=ep.get("episodeNumber") or 0,
            episode_file_id=r.get("episodeFileId") or ep.get("episodeFileId"),
            sonarr_path=path,
            local_path=path_mapper(path),
            release_group=rdata.get("releaseGroup"),
            now=now,
            settle_minutes=settle_minutes,
        ))
    return items, max_id


# ── rclone (direct Google Drive access; RaiDrive listings can be stale) ──

RCLONE_NOT_FOUND_CODES = (3, 4)  # 3 = directory not found, 4 = file not found
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _rclone(args: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(["rclone", *args], capture_output=True, text=True, timeout=timeout,
                          creationflags=_NO_WINDOW)


def rclone_exists(remote: str) -> bool:
    proc = _rclone(["lsjson", "--stat", remote], timeout=120)
    if proc.returncode == 0:
        return True
    if proc.returncode in RCLONE_NOT_FOUND_CODES:
        return False
    raise RuntimeError(f"rclone lsjson falhou (exit {proc.returncode}): {(proc.stderr or '').strip()[-300:]}")


def rclone_size(remote: str) -> int:
    """Size in bytes of a file on the remote (raises if missing or on error)."""
    proc = _rclone(["lsjson", "--stat", remote], timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"rclone lsjson falhou (exit {proc.returncode}): {(proc.stderr or '').strip()[-300:]}")
    return int(json.loads(proc.stdout or "{}").get("Size") or 0)


def rclone_head(remote: str, dst: str, nbytes: int) -> None:
    """Download only the first nbytes of a remote file (enough for ffprobe to read the headers)."""
    with open(dst, "wb") as out:
        proc = subprocess.run(["rclone", "cat", "--count", str(int(nbytes)), remote], stdout=out,
                              stderr=subprocess.PIPE, timeout=300, creationflags=_NO_WINDOW)
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()[-300:]
        raise RuntimeError(f"rclone cat falhou (exit {proc.returncode}): {err}")


def rclone_delete(remote: str) -> None:
    proc = _rclone(["deletefile", remote], timeout=300)
    if proc.returncode in (0, *RCLONE_NOT_FOUND_CODES):
        return
    raise RuntimeError(f"rclone deletefile falhou (exit {proc.returncode}): {(proc.stderr or '').strip()[-300:]}")


# ── Worker ─────────────────────────────────────────────────────────


@dataclass
class WorkerDeps:
    get_config: Callable[[], dict]
    running_job_id: Callable[[], "str | None"]
    analyze: Callable[[str], dict]
    start_job: Callable[[dict, str], "str | None"]
    job_state: Callable[[str], "dict | None"]
    plex_sessions: Callable[[], list]
    delete_file: Callable[[str], None]
    sonarr_rescan: Callable[[int], None]
    plex_refresh: Callable[[str], None]
    log: Callable[[str], None]
    save_history_id: Callable[[int], None]
    sonarr_request: Callable
    map_path: Callable[[str], str]
    remote_exists: "Callable[[str], bool] | None" = None
    remote_delete: "Callable[[str], None] | None" = None
    # (local path, rclone path) -> analysis like `analyze`, from a sample of the remote file
    analyze_remote: "Callable[[str, str], dict] | None" = None
    # rclone path -> size in bytes (checks that an Acervo item's file is still the one analysed)
    remote_size: "Callable[[str], int] | None" = None
    radarr_request: "Callable | None" = None
    radarr_rescan: "Callable[[int], None] | None" = None
    save_radarr_history_id: "Callable[[int], None] | None" = None
    # item -> "done" | "wait" (Sonarr/Radarr does not show the new file yet)
    unmonitor: "Callable[[dict], str] | None" = None
    # (kind, data) -> None; kind "warning" | "failure"
    notify: "Callable[[str, dict], None] | None" = None
    # job id -> True when the running batch was asked to stop after its current episode
    request_stop: "Callable[[str], bool] | None" = None


def _label(item: dict) -> str:
    return item_label(item)


def _fix_mojibake(text: str) -> str:
    """Undo UTF-8 read as cp1252/latin-1 ("LÃ¡" -> "Lá"), as older jobs recorded it."""
    for codec in ("cp1252", "latin-1"):
        try:
            return text.encode(codec).decode("utf-8")
        except UnicodeError:
            continue
    return text


def _basename(path: str) -> str:
    name = str(path or "").replace("\\", "/").rsplit("/", 1)[-1]
    return unicodedata.normalize("NFC", _fix_mojibake(name)).casefold()


def _event_for(item: dict, events: list[dict]) -> dict | None:
    """The runner's series event for this item's file (matched by file name: the runner
    reports the source as a resolved path, e.g. UNC instead of Y:)."""
    name = _basename(item.get("local_path") or "")
    if not name:
        return None
    return next((e for e in reversed(events) if _basename(e.get("source") or "") == name), None)


class AutoWorker:
    def __init__(self, queue: AutoQueue, deps: WorkerDeps) -> None:
        self.queue = queue
        self.deps = deps
        self._last_history_scan = 0.0

    # One pass of the state machine. Order: finished jobs, safe swaps, new conversion.
    def tick(self, now: float) -> None:
        cfg = self.deps.get_config()
        if self._check_converting(now):
            return
        if self._swap_one(now, cfg):
            return
        self._unmonitor_one(now)
        if cfg.get("paused"):
            self._pause_batches()
            return
        # Outside the window only items marked "ignore window" (from the Acervo) may start.
        only_ignore_window = not in_window(datetime.fromtimestamp(now), cfg.get("window_start", ""),
                                           cfg.get("window_end", ""))
        if self.deps.running_job_id() is not None:
            self._yield_acervo_batch(not only_ignore_window, now)
            return
        self._start_next(now, cfg, only_ignore_window)

    def _pause_batches(self) -> None:
        """Automation paused: a running batch stops after the episode being converted (upload
        included); the episodes not started go back to pending and the batch continues when the
        pause is lifted."""
        if not self.deps.request_stop:
            return
        by_job: dict[str, list[dict]] = {}
        for item in self.queue.by_status("converting"):
            by_job.setdefault(item.get("job_id") or "", []).append(item)
        for job_id, items in by_job.items():
            if not job_id or len(items) < 2 or all(i.get("stop_requested") for i in items):
                continue
            if not self.deps.request_stop(job_id):
                continue
            for item in items:
                self.queue.update(item["id"], stop_requested="lote parado pela pausa da automação; continua ao retomar",
                                  yield_to=None)
            self.deps.log(f"[auto] Automacao pausada: lote (job {job_id}) para depois do episodio atual; "
                          f"os nao iniciados voltam para a fila")

    def _yield_acervo_batch(self, auto_can_start: bool, now: float | None = None) -> None:
        """Stop a running batch after the episode being converted (the runner gets a stop file); the episodes
        not started go back to pending. Happens when an automation item waits while an Acervo batch runs, or
        when the user prioritized a ready item (any batch without a prioritized item gives way to it)."""
        if not self.deps.request_stop:
            return
        pending = self.queue.by_status("pending")
        auto_waiting = acervo_blocked(pending, auto_can_start)
        ready_now = time.time() if now is None else now
        priority_ids = [i["id"] for i in pending
                        if is_prioritized(i) and float(i.get("available_at") or 0) <= ready_now
                        and (auto_can_start or i.get("ignore_window"))]
        auto_ids = [i["id"] for i in pending if item_category(i) == "auto"] if auto_waiting else []
        priority_waiting = bool(priority_ids)
        if not auto_waiting and not priority_waiting:
            return
        by_job: dict[str, list[dict]] = {}
        for item in self.queue.by_status("converting"):
            by_job.setdefault(item.get("job_id") or "", []).append(item)
        for job_id, items in by_job.items():
            if not job_id or len(items) < 2 or all(i.get("stop_requested") for i in items):
                continue
            if priority_waiting and not any(is_prioritized(i) for i in items):
                note = "lote pausado: item com prioridade passou na frente; o lote continua depois dele"
                why = "Item com prioridade na fila"
                yield_to = priority_ids
            elif auto_waiting and all(item_category(i) == "acervo" for i in items):
                note = "lote pausado: item da automação passou na frente; o lote continua depois dele"
                why = "Item da automacao na fila"
                yield_to = auto_ids
            else:
                continue
            if not self.deps.request_stop(job_id):
                continue
            for item in items:
                self.queue.update(item["id"], stop_requested=note, yield_to=yield_to)
            self.deps.log(f"[auto] {why}: lote (job {job_id}) para depois do "
                          f"episodio atual; os nao iniciados voltam para a fila")

    def _check_converting(self, now: float) -> bool:
        """Follow running jobs. A batch job reports each episode as it finishes, so its
        items become 'converted' (and can be swapped) while the rest is still encoding."""
        changed = False
        by_job: dict[str, list[dict]] = {}
        for item in self.queue.by_status("converting"):
            by_job.setdefault(item.get("job_id") or "", []).append(item)
        for job_id, items in by_job.items():
            state = self.deps.job_state(job_id)
            if state is None:
                for item in items:
                    self.queue.update(item["id"], status="pending", job_id=None, last_job_id=item.get("job_id"), available_at=now,
                                      note="job perdido; reenfileirado")
                changed = True
                continue
            running = bool(state.get("running"))
            events = state.get("series_events") or []
            for item in items:
                event = _event_for(item, events)
                if event is None and len(items) == 1 and not running and state.get("exit_code") in (0, None):
                    # single-file job whose event source could not be matched by name
                    event = next((e for e in events if e.get("status", "success") == "success" and e.get("output")), None)
                if event is not None and event.get("status", "success") == "success" and event.get("output"):
                    self.queue.update(item["id"], status="converted", output=event["output"],
                                      swap_after=now, error=None, note=None, reconvert=None)
                    self.deps.log(f"[auto] Convertido: {_label(item)} -> {event['output']}")
                    changed = True
                elif event is None and not running and item.get("stop_requested"):
                    # batch stopped for an automation/prioritized item: not a failure, back to the queue
                    self.queue.update(item["id"], status="pending", job_id=None, last_job_id=item.get("job_id"),
                                      stop_requested=None, available_at=now,
                                      resume_after=list(item.get("yield_to") or []), yield_to=None,
                                      note=item["stop_requested"] if isinstance(item["stop_requested"], str)
                                      else "lote interrompido: a automação tem prioridade")
                    changed = True
                elif event is None and not running and any(
                        _event_for(other, events) is not None for other in items if other is not item):
                    # the batch ended (killed/crashed) before this episode: it was never tried,
                    # so it goes back without counting an attempt
                    self.queue.update(item["id"], status="pending", job_id=None, last_job_id=item.get("job_id"),
                                      available_at=now, note="lote encerrado antes deste episódio; reenfileirado")
                    changed = True
                elif event is not None or not running:
                    detail = (event or {}).get("error") or f"exit={state.get('exit_code')}"
                    self._conversion_failed(item, now, f"conversao falhou ({detail})")
                    changed = True
        return changed

    def _conversion_failed(self, item: dict, now: float, error: str) -> None:
        attempts = int(item.get("attempts") or 0) + 1
        if attempts >= MAX_ATTEMPTS:
            self.queue.update(item["id"], status="failed", attempts=attempts, error=error, job_id=None,
                              last_job_id=item.get("job_id"))  # the "Log" button still finds the runner log
            self.deps.log(f"[auto] Falhou: {_label(item)}: {error}")
        else:
            self.queue.update(item["id"], status="pending", attempts=attempts, error=error, job_id=None,
                              last_job_id=item.get("job_id"),
                              available_at=now + CONVERSION_RETRY_SECONDS)

    def swap(self, item: dict, now: float, check_plex: bool = True) -> bool:
        """Delete the original and notify Sonarr/Plex. Returns True when done."""
        cfg = self.deps.get_config()
        plex_on = bool(cfg.get("plex_url"))
        if check_plex and plex_on:
            try:
                sessions = self.deps.plex_sessions()
            except Exception as exc:  # noqa: BLE001 - never delete when unsure
                self.queue.update(item["id"], swap_after=now + SWAP_RETRY_SECONDS,
                                  note=f"Plex indisponivel ({exc}); troca adiada")
                return False
            if item_kind(item) == "movie":
                playing = movie_is_playing(sessions, item.get("title", ""), item.get("year"), item.get("sonarr_path"))
            else:
                playing = episode_is_playing(sessions, item.get("series_title", ""), item.get("season", 0),
                                             item.get("episode", 0), item.get("sonarr_path"))
            if playing:
                self.queue.update(item["id"], swap_after=now + SWAP_RETRY_SECONDS,
                                  note="em reproducao no Plex; troca adiada")
                return False
        original = item.get("local_path") or ""
        output = item.get("output") or ""
        if original and original.replace("\\", "/").casefold() != output.replace("\\", "/").casefold():
            try:
                if not os.path.isfile(original) and item.get("rclone_src") and self.deps.remote_delete:
                    # The mount never showed this file (stale RaiDrive listing): delete it on the Drive.
                    self.deps.remote_delete(item["rclone_src"])
                else:
                    self.deps.delete_file(original)
            except Exception as exc:  # noqa: BLE001
                self.queue.update(item["id"], swap_after=now + SWAP_RETRY_SECONDS,
                                  note=f"nao foi possivel apagar o original: {exc}")
                return False
        notes = []
        if item_kind(item) == "movie":
            if item.get("movie_id") and self.deps.radarr_rescan:
                try:
                    self.deps.radarr_rescan(int(item["movie_id"]))
                except Exception as exc:  # noqa: BLE001
                    notes.append(f"rescan Radarr falhou: {exc}")
        elif item.get("series_id"):
            try:
                self.deps.sonarr_rescan(int(item["series_id"]))
            except Exception as exc:  # noqa: BLE001
                notes.append(f"rescan Sonarr falhou: {exc}")
        if plex_on and item.get("sonarr_path"):
            try:
                self.deps.plex_refresh(posixpath.dirname(item["sonarr_path"].replace("\\", "/")))
            except Exception as exc:  # noqa: BLE001
                notes.append(f"refresh Plex falhou: {exc}")
        fields = {"status": "done", "note": "; ".join(notes) or None, "error": None, "finished_at": now}
        if cfg.get("unmonitor_after") and self.deps.unmonitor:
            fields.update(unmonitor="pending", unmonitor_after=now + UNMONITOR_FIRST_DELAY, unmonitor_attempts=0)
        self.queue.update(item["id"], **fields)
        self.deps.log(f"[auto] Concluido: {_label(item)}")
        return True

    def _rescan(self, item: dict) -> None:
        try:
            if item_kind(item) == "movie":
                if item.get("movie_id") and self.deps.radarr_rescan:
                    self.deps.radarr_rescan(int(item["movie_id"]))
            elif item.get("series_id"):
                self.deps.sonarr_rescan(int(item["series_id"]))
        except Exception:  # noqa: BLE001 - next attempt rescans again
            pass

    def _unmonitor_one(self, now: float) -> bool:
        """Unmonitor one swapped item in Sonarr/Radarr once it shows the new file."""
        if not self.deps.unmonitor or not self.deps.get_config().get("unmonitor_after"):
            return False
        for item in self.queue.by_status("done"):
            if item.get("unmonitor") != "pending" or float(item.get("unmonitor_after") or 0) > now:
                continue
            attempts = int(item.get("unmonitor_attempts") or 0) + 1
            try:
                answer = self.deps.unmonitor(item)
                note = None
            except Exception as exc:  # noqa: BLE001
                answer, note = "wait", f"desmonitorar falhou: {exc}"
            if answer == "done":
                self.queue.update(item["id"], unmonitor="done", unmonitor_attempts=attempts)
                self.deps.log(f"[auto] Desmonitorado: {_label(item)}")
            elif answer == "not_dual":
                # Not DUAL: keep it monitored so Sonarr/Radarr still grab the DUAL release.
                self.queue.update(item["id"], unmonitor="not_dual", unmonitor_attempts=attempts,
                                  note="mantido monitorado: arquivo sem DUAL (aguarda versão dublada)")
                self.deps.log(f"[auto] Mantido monitorado (sem DUAL): {_label(item)}")
            elif attempts >= UNMONITOR_MAX_ATTEMPTS:
                text = f"Não foi possível desmonitorar {_label(item)}: o Sonarr/Radarr não mostrou o arquivo novo"
                self.queue.update(item["id"], unmonitor="gave_up", unmonitor_attempts=attempts, note=note or text)
                self.deps.log(f"[auto] {text}")
                if self.deps.notify:
                    try:
                        self.deps.notify("warning", {"text": text})
                    except Exception:  # noqa: BLE001
                        pass
            else:
                # The mount may not have shown the new file at the last rescan: ask again.
                self._rescan(item)
                self.queue.update(item["id"], unmonitor_attempts=attempts,
                                  unmonitor_after=now + UNMONITOR_RETRY_SECONDS, note=note)
            return True
        return False

    def _swap_one(self, now: float, cfg: dict) -> bool:
        for item in self.queue.by_status("converted"):
            if float(item.get("swap_after") or 0) <= now:
                self.swap(item, now)
                return True
        return False

    def _start_next(self, now: float, cfg: dict, only_ignore_window: bool = False) -> None:
        # Automation (Sonarr/Radarr) items first; Acervo items only while no automation item is pending.
        hold_acervo = acervo_blocked(self.queue.by_status("pending"), auto_can_start=not only_ignore_window)
        active = self.queue.by_status("pending", "converting")
        active_set = {i["id"] for i in active}

        def allowed(i: dict, lead: dict | None = None) -> bool:
            # a prioritized item or a resuming batch (and the episodes batched with it) is never held for
            # the automation
            if hold_acervo and item_category(i) == "acervo" and not jumps_queue(lead or i, active_set):
                return False
            return not only_ignore_window or bool(i.get("ignore_window"))
        item = next((i for i in by_priority(self.queue.ready(now), active) if allowed(i)), None)
        if not item:
            return
        prepared = self._prepare(item, now, cfg)
        if not prepared:
            return
        mode, remote = prepared
        batch = [(item, remote)]
        if item_kind(item) == "episode" and item.get("series_id"):
            # Same-series episodes that are ready too (season pack) go in the same job.
            for other in by_priority(self.queue.ready(now), active):
                if len(batch) >= BATCH_MAX:
                    break
                if (other["id"] == item["id"] or item_kind(other) != "episode" or not allowed(other, item)
                        or item_category(other) != item_category(item)
                        or other.get("series_id") != item.get("series_id")):
                    continue
                other_prepared = self._prepare(other, now, cfg)
                if other_prepared and other_prepared[0] == mode:
                    batch.append((other, other_prepared[1]))
        job_items = [dict(i, rclone_src=r) if r else i for i, r in batch]
        job_id = self.deps.start_job(job_items, mode)
        if not job_id:
            return  # busy; try again next tick
        for i, r in batch:
            notes = []
            if len(batch) > 1:
                notes.append(f"lote de {len(batch)} episodios desta serie")
            if r:
                notes.append("Y: ainda nao mostra o arquivo; lendo direto do Drive via rclone")
            fields = {"status": "converting", "job_id": job_id, "mode": mode, "note": "; ".join(notes) or None,
                      "error": None, "stop_requested": None,  # the previous attempt's error no longer applies
                      "resume_after": None, "yield_to": None}
            if r:
                fields["rclone_src"] = r
            self.queue.update(i["id"], **fields)
        if len(batch) > 1:
            names = ", ".join(_label(i) for i, _ in batch)
            via = sum(1 for _, r in batch if r)
            extra = f", {via} via rclone" if via else ""
            self.deps.log(f"[auto] Convertendo lote de {len(batch)} (modo {mode}{extra}, job {job_id}): {names}")
        elif remote:
            self.deps.log(f"[auto] Convertendo via rclone: {_label(item)} (job {job_id})")
        else:
            self.deps.log(f"[auto] Convertendo: {_label(item)} (modo {mode}, job {job_id})")

    def _prepare(self, item: dict, now: float, cfg: dict, follow: bool = True) -> "tuple[str, str | None] | None":
        """(mode, rclone source or None) when the item can be converted now.

        Otherwise the item is updated (skipped / failed / waiting for the file) and None returned.
        """
        path = item.get("local_path") or ""
        groups = cfg.get("skip_groups") or []
        # an explicit reconversion (broken tagged output) runs even for an ignored group's original
        if not item.get("reconvert") and is_optimized_release(path, item.get("release_group"), groups):
            self.queue.update(item["id"], status="skipped", note="midia ja otimizada (grupo ignorado)")
            return None
        if not os.path.isfile(path) and path == item.get("sonarr_path") and path.startswith("/"):
            self.queue.update(item["id"], status="failed",
                              error="caminho do Sonarr fora de sonarr_path_root (configure o mapeamento)")
            return None
        if not os.path.isfile(path):
            remote, remote_note = self._remote_source(path, cfg)
            if remote:
                if self._forced_still_valid(item, lambda: self.deps.remote_size(remote) if self.deps.remote_size else None):
                    return item["forced_mode"], remote
                return self._remote_mode(item, path, remote)
            if follow and self._follow_moved_file(item, now):
                return self._prepare(item, now, cfg, follow=False) if item["status"] == "pending" else None
            waiting_since = max(float(item.get("created_at") or now), float(item.get("path_changed_at") or 0))
            if now - waiting_since > MISSING_GIVE_UP_SECONDS:
                self.queue.update(item["id"], status="failed", error="arquivo nao apareceu no drive em 24h")
            else:
                recheck = max(1, int(cfg.get("recheck_minutes") or 2)) * 60
                self.queue.update(item["id"], available_at=now + recheck,
                                  note=remote_note or "aguardando arquivo aparecer no drive")
            return None
        if self._forced_still_valid(item, lambda: os.path.getsize(path)):
            return item["forced_mode"], None  # mode chosen in the Acervo: no new analysis
        try:
            analysis = self.deps.analyze(path)
        except Exception as exc:  # noqa: BLE001
            self.queue.update(item["id"], status="failed", error=f"analise falhou: {exc}")
            return None
        mode = analysis.get("recommended_mode") or "full"
        if mode == "skip":
            self.queue.update(item["id"], status="skipped", note=analysis.get("skip_reason") or "ja no padrao")
            return None
        return mode, None

    def _follow_moved_file(self, item: dict, now: float) -> bool:
        """Radarr/Sonarr moved or renamed the file after it was queued (issue #18): point the item at the
        current path, or skip it when another item already covers that path. False when nothing changed."""
        if item.get("reconvert"):
            return False  # the service may point at the broken output this item is meant to replace
        try:
            current = arr_current_file(item, self.deps.sonarr_request, self.deps.radarr_request)
        except Exception:  # noqa: BLE001 - service unreachable: keep waiting for the known path
            return False
        old = item.get("sonarr_path") or ""
        if not current or current["path"] == old:
            return False
        local_path = self.deps.map_path(current["path"])
        if any(i["id"] != item["id"] and _norm_path(i.get("local_path")) == _norm_path(local_path)
               for i in self.queue.by_status("pending", "converting", "converted")):
            fields = {"status": "skipped", "note": "arquivo mudou de lugar; outro item da fila ja cobre o caminho atual"}
        else:
            fields = {"sonarr_path": current["path"], "local_path": local_path,
                      "release_group": current.get("releaseGroup"), "path_changed_at": now,
                      "movie_file_id" if item_kind(item) == "movie" else "episode_file_id": current.get("id")}
            if not item.get("forced_size") and posixpath.basename(old) != posixpath.basename(current["path"]):
                fields["forced_mode"] = None  # maybe another file: analyse it
        self.queue.update(item["id"], **fields)
        item.update(fields)
        self.deps.log(f"[auto] {_label(item)}: arquivo mudou de lugar: {old} -> {current['path']}")
        return True

    def _forced_still_valid(self, item: dict, current_size) -> bool:
        """An Acervo mode applies only to the file that was analysed. If the file changed since (an upgrade
        imported under the same name), the mode is dropped and the item is analysed like any other."""
        if not item.get("forced_mode"):
            return False
        expected = item.get("forced_size")
        if not expected:
            return True
        try:
            size = current_size()
        except Exception:  # noqa: BLE001 - cannot tell: analyse again rather than trust a stale mode
            size = None
        if size == int(expected):
            return True
        self.deps.log(f"[auto] {_label(item)}: arquivo mudou desde a analise do Acervo; analisando de novo")
        self.queue.update(item["id"], forced_mode=None, note="arquivo mudou desde a analise do Acervo")
        item["forced_mode"] = None
        return False

    def _remote_mode(self, item: dict, path: str, remote: str) -> "tuple[str, str] | None":
        """Mode for a file only visible through rclone: probe a sample of it; full if that fails."""
        if not self.deps.analyze_remote:
            return "full", remote
        try:
            analysis = self.deps.analyze_remote(path, remote)
        except Exception as exc:  # noqa: BLE001 - unknown streams: convert everything
            self.deps.log(f"[auto] Analise via rclone falhou ({_label(item)}): {exc}; usando modo full")
            return "full", remote
        mode = analysis.get("recommended_mode") or "full"
        if mode == "skip":
            self.queue.update(item["id"], status="skipped", note=analysis.get("skip_reason") or "ja no padrao")
            return None
        return mode, remote

    def _remote_source(self, path: str, cfg: dict) -> tuple["str | None", "str | None"]:
        """(rclone path, None) when the file is on the Drive; (None, note) otherwise."""
        if not self.deps.remote_exists:
            return None, None
        remote = rclone_remote_path(path, cfg.get("rclone_local_root", ""), cfg.get("rclone_remote", ""))
        if not remote:
            return None, None
        try:
            if self.deps.remote_exists(remote):
                return remote, None
        except Exception as exc:  # noqa: BLE001
            return None, f"aguardando arquivo; rclone falhou: {exc}"
        return None, "aguardando arquivo aparecer no drive (nem o rclone encontrou ainda)"

    def scan_history(self, now: float) -> int:
        cfg = self.deps.get_config()
        since = int(cfg.get("last_history_id") or 0)
        items, max_id = sonarr_history_items(self.deps.sonarr_request, since, self.deps.map_path,
                                             now, int(cfg.get("settle_minutes") or 0))
        added = self.queue.add(items) if items else 0
        if max_id != since:
            self.deps.save_history_id(max_id)
        return added

    def scan_radarr_history(self, now: float) -> int:
        cfg = self.deps.get_config()
        if not cfg.get("radarr_enabled") or not self.deps.radarr_request:
            return 0
        since = int(cfg.get("radarr_last_history_id") or 0)
        items, max_id = radarr_history_items(self.deps.radarr_request, since, self.deps.map_path,
                                             now, int(cfg.get("settle_minutes") or 0))
        added = self.queue.add(items) if items else 0
        if max_id != since and self.deps.save_radarr_history_id:
            self.deps.save_radarr_history_id(max_id)
        return added

    def scan_all(self, now: float) -> None:
        """Sonarr then Radarr; a failure in one never stops the other."""
        try:
            added = self.scan_history(now)
            if added:
                self.deps.log(f"[auto] Historico do Sonarr: {added} episodio(s) novos na fila")
        except Exception as exc:  # noqa: BLE001
            self.deps.log(f"[auto] Varredura do historico do Sonarr falhou: {exc}")
        try:
            added = self.scan_radarr_history(now)
            if added:
                self.deps.log(f"[auto] Historico do Radarr: {added} filme(s) novos na fila")
        except Exception as exc:  # noqa: BLE001
            self.deps.log(f"[auto] Varredura do historico do Radarr falhou: {exc}")

    def scan_due(self, now: float) -> bool:
        minutes = max(1, int(self.deps.get_config().get("scan_minutes") or 2))
        return now - self._last_history_scan >= minutes * 60

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            now = time.time()
            enabled = bool(self.deps.get_config().get("enabled", True))
            if enabled and self.scan_due(now):
                self._last_history_scan = now
                self.scan_all(now)
            try:
                self.tick(now)
            except Exception as exc:  # noqa: BLE001
                self.deps.log(f"[auto] Erro no worker: {exc}")
            stop.wait(TICK_SECONDS)
