#!/usr/bin/env python3
"""Cross-platform SMA runner with real-time logging.

Features:
- Processes one video file or all videos in a folder
- Optional recursive folder traversal
- Full raw logs written to file
- Clean console mode with single progress line (default)
- Wrapper around sickbeard_mp4_automator/manual.py
"""

from __future__ import annotations

import argparse
import builtins
import configparser
import functools
from functools import lru_cache
import shutil
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from typing import Iterable
import unicodedata
from urllib.error import URLError
from urllib.request import Request, urlopen

from modes import PARTS, compose_profile, detect_platform, mode_parts, parse_mode
from precheck import check_before_convert, ffmpeg_version_line, is_broken_ffmpeg, profile_ffmpeg
from profile_check import check_profile
from validate_output import ValidationResult, validate


VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".m4v"}

# External subtitle-like files that should follow the video into work/staging
# directories so the encoder can detect and embed them.
RELATED_FILE_EXTENSIONS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".smi"}
# .sub/.idx can be binary VobSub: never re-encoded.
TEXT_SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".vtt", ".smi"}

FAILURE_PATTERNS = [
    "There was an error processing file",
    "Error converting file",
    "FFMpegConvertError",
    "Error opening output file",
    "Error opening output files",
    "Unknown encoder",
    "Encoder not found",
]

PROGRESS_RE = re.compile(r"^\[[#\s]+\]\s*(\d+)%")

IMPORTANT_SCREEN_PATTERNS = [
    "created.",
    "Tagging file:",
    "Tags written successfully",
    "There was an error processing file",
    "Error converting file",
    "FFMpegConvertError",
    "Unknown encoder",
    "Encoder not found",
]


# Background pre-download/upload threads print alongside the encoder output.
# Each print() is written in a single locked call so lines never interleave
# (the web UI parses whole lines such as "MM_SERIES_EVENT {...}").
_PRINT_LOCK = threading.RLock()


def print(*args, sep: str = " ", end: str = "\n", file=None, flush: bool = False) -> None:  # noqa: A001
    text = sep.join(str(a) for a in args) + end
    with _PRINT_LOCK:
        try:
            builtins.print(text, end="", file=file, flush=flush)
        except UnicodeEncodeError:  # console (cp1252 on Windows) without the character: show "?" and go on
            encoding = getattr(file or sys.stdout, "encoding", None) or "ascii"
            text = text.encode(encoding, "replace").decode(encoding)
            builtins.print(text, end="", file=file, flush=flush)


# Minimum free space to keep in work_dir after a pre-download.
PREFETCH_FREE_MARGIN_BYTES = 10 * 1024 ** 3
# A finished pre-download gets "<name>.mmprefetch" (its size) next to it. When a batch is stopped to let a
# priority item through, the downloaded episodes stay in work_dir and the job that resumes the batch uses them.
PREFETCH_MARK_SUFFIX = ".mmprefetch"
PREFETCH_KEEP_SECONDS = 3 * 86400  # kept downloads nobody resumed are deleted after this

# rclone executable used when a --file-list entry carries an rclone source
# (the Y: mount can keep a stale folder listing; rclone reads the Drive directly).
RCLONE_BIN = os.environ.get("MM_RCLONE", "rclone")


def ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def sanitize_name(name: str) -> str:
    translation = str.maketrans({" ": "_", "/": "_", "\\": "_", ":": "_"})
    return name.translate(translation)


def default_paths(base_dir: Path) -> tuple[Path, Path, Path, Path]:
    sma_root = base_dir / "sickbeard_mp4_automator"
    config_file = base_dir / "sma-h264" / "config" / "autoProcess.qsv.fast.ini"
    log_dir = base_dir / "logs"

    if os.name == "nt":
        candidates = [
            sma_root / ".venv" / "Scripts" / "python.exe",
            sma_root / ".venv" / "Scripts" / "python3.exe",
        ]
    else:
        candidates = [
            sma_root / ".venv" / "bin" / "python3",
            sma_root / ".venv" / "bin" / "python",
        ]

    python_bin = next((c for c in candidates if c.is_file()), Path(sys.executable))
    return sma_root, config_file, python_bin, log_dir


def detect_sma_python(sma_root: Path) -> Path:
    if os.name == "nt":
        candidates = [
            sma_root / ".venv" / "Scripts" / "python.exe",
            sma_root / ".venv" / "Scripts" / "python3.exe",
        ]
    else:
        candidates = [
            sma_root / ".venv" / "bin" / "python3",
            sma_root / ".venv" / "bin" / "python",
        ]

    return next((c for c in candidates if c.is_file()), Path(sys.executable))


def build_parser(base_dir: Path) -> argparse.ArgumentParser:
    sma_root, config_file, _python_bin, log_dir = default_paths(base_dir)

    parser = argparse.ArgumentParser(
        description="Run SMA manual.py with real-time logs (cross-platform)."
    )

    parser.add_argument("--input", required=False, default=None, help="Input video file or folder (nao necessario quando origin_path esta em config.ini)")
    parser.add_argument("--origin-path", default=None, help="Pasta de origem dos arquivos (ativa modo cloud, substitui config.ini origin_path)")
    parser.add_argument(
        "--delete-original",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Apagar (ou --no-delete-original para manter) o original na origem apos conversao e move. Quando omitido, usa config.ini",
    )
    parser.add_argument("--config", default=str(config_file), help="Perfil reserva (padrao: autoProcess.qsv.fast.ini); a pasta dele e onde os perfis de plataforma sao procurados")
    parser.add_argument("--config-macos", default=None, help="Config for full mode on macOS")
    parser.add_argument("--config-nvidia", default=None, help="Config for full mode on NVIDIA hosts")
    parser.add_argument("--config-rtx3070", default=None, help="Config for full mode on NVIDIA RTX 3070 hosts")
    parser.add_argument("--config-qsv", default=None, help="Config for full mode on Intel Quick Sync hosts")
    parser.add_argument("--config-qsv-fast", default=None, help="Config for full mode on Intel Quick Sync (fast)")
    parser.add_argument("--config-qsv-quality", default=None, help="Config for full mode on Intel Quick Sync (quality)")
    parser.add_argument("--config-cpu", default=None, help="Config for full mode on CPU fallback")
    parser.add_argument("--config-amd", default=None, help="Config for full mode on AMD VAAPI hosts")
    parser.add_argument("--config-bc250", default=None, help="Config for full mode on AMD BC-250 (CPU fallback)")
    parser.add_argument("--config-audio", default=None, help="Config for mode=audio")
    parser.add_argument("--config-video", default=None, help="Config for mode=video")
    parser.add_argument("--config-legendas", default=None, help="Config for mode=legendas")
    parser.add_argument("--config-anime", default=None, help="Config for anime modes (full-anime, video-anime, audio-anime, legendas-anime)")
    parser.add_argument("--sma-root", default=str(sma_root), help="Path to sickbeard_mp4_automator")
    parser.add_argument("--python", default=None, help="Python executable to run SMA")
    parser.add_argument("--tvdbid", default=None, help="TVDB ID for episode title enrichment and SMA metadata hint")
    parser.add_argument("--media", choices=("episode", "movie"), default="episode",
                        help="episode (padrao) ou movie: filme usa -tmdb no SMA e nome Titulo.(Ano)...[-Tag]")
    parser.add_argument("--tmdbid", default=None, help="TMDB ID do filme (--media movie)")
    parser.add_argument("--movie-title", default=None, help="Titulo do filme (--media movie; padrao: pasta 'Titulo (Ano)')")
    parser.add_argument("--movie-year", default=None, help="Ano do filme (--media movie; padrao: pasta 'Titulo (Ano)')")
    parser.add_argument("--skip-tag", default=None, help="Tag dos arquivos convertidos: entra no nome (Serie...H.264-Tag.mkv) e faz pular o que ja tem a tag (padrao: config.ini skip_tag; vazio = sem tag)")
    parser.add_argument("--file-list", default=None, help="JSON file containing a list of absolute video paths to process (modo automatico)")
    parser.add_argument("--stop-file", default=None,
                        help="Se este arquivo existir, termina o episodio atual (inclusive o envio) e para o lote "
                             "(a automacao usa para dar prioridade a itens novos)")
    parser.add_argument("--log-dir", default=str(log_dir), help="Directory where logs are saved")
    parser.add_argument("--output-dir", default=None, help="Destination for converted files (default: <input>/convertidos)")
    parser.add_argument("--work-dir", default=str(base_dir / "_work"), help="Temporary work directory used when not running in-place")
    parser.add_argument("--in-place", action="store_true", help="Process original file directly (SMA may rename source to .original)")
    parser.add_argument("--use-work-copy", action="store_true", help="Deprecated compatibility flag (staging is default now)")
    parser.add_argument("--allow-stage-copy", action="store_true", help="Allow copy fallback during staging if hardlink/symlink fails")
    parser.add_argument("--keep-relative", action="store_true", help="Preserve relative paths under output-dir when processing folders")
    parser.add_argument(
        "--mode",
        type=parse_mode,
        default=None,
        help="Processing mode: full, video, audio, legendas, video+legendas, audio+legendas, video+audio "
             "(+ sufixo -anime). Quando omitido, usa config.ini ou full",
    )
    parser.add_argument(
        "--platform-target",
        choices=["auto", "macos", "nvidia", "rtx3070", "qsv", "qsv-fast", "qsv-quality", "amd", "bc250", "cpu"],
        default=None,
        help="Target platform profile for full mode (auto detects host capability; quando omitido, usa config.ini ou auto)",
    )

    parser.add_argument(
        "--recursive",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Recursively scan input folders (quando omitido, usa config.ini)",
    )
    parser.add_argument(
        "--prefetch",
        type=int,
        default=None,
        help="Modo cloud: quantos episodios seguintes baixar em segundo plano enquanto converte (0 desativa; padrao: config.ini prefetch ou 2)",
    )
    parser.add_argument("--force-convert", action="store_true", help="Enable -fc")
    parser.add_argument("--allow-delete", action="store_true", help="Allow original deletion (do not pass -nd)")
    parser.add_argument("--no-auto", action="store_true", help="Do not pass -a")
    parser.add_argument("--options-only", action="store_true", help="Pass -oo (preview only)")
    parser.add_argument(
        "--extra",
        action="append",
        default=[],
        help="Extra manual.py args; can be used multiple times, ex: --extra '-pr --minsize 100'",
    )
    parser.add_argument(
        "--skip-profile-check",
        action="store_true",
        help="Nao conferir o perfil contra sma-h264/padrao.ini antes de comecar",
    )
    parser.add_argument(
        "--verbose-screen",
        action="store_true",
        help="Show full SMA output on screen (default is clean mode)",
    )

    return parser


def resolve_mode_config(args: argparse.Namespace, composed_dir: Path | None = None) -> Path:
    """Profile for the mode: the platform's full profile (anime.ini for -anime) for full; for any
    other mode a copy of it with the parts the mode does not process set to copy."""
    return resolve_profiles(args, composed_dir)[0]


def resolve_profiles(args: argparse.Namespace, composed_dir: Path | None = None) -> tuple[Path, Path]:
    """(perfil que o SMA vai usar, perfil completo de onde ele saiu). O completo é o que o
    checkup de padrão confere: o composto zera de propósito chaves das partes copiadas."""
    mode = parse_mode(args.mode)
    parts, anime = mode_parts(mode)
    explicit = {"audio": args.config_audio, "video": args.config_video, "legendas": args.config_legendas}
    if not anime and explicit.get(mode):
        ini = Path(explicit[mode]).expanduser().resolve()
        return ini, ini
    full_ini = _full_profile(args, anime)
    if len(parts) == len(PARTS):
        return full_ini, full_ini
    out_dir = composed_dir or Path(tempfile.gettempdir()) / "mm-profiles"
    name = full_ini.stem.removeprefix("autoProcess.").removeprefix("autoProcess")
    return compose_profile(full_ini, mode, out_dir / f"autoProcess.{name or 'base'}.{mode}.ini").resolve(), full_ini


def _full_profile(args: argparse.Namespace, anime: bool) -> Path:
    base = Path(args.config).expanduser().resolve()
    if anime:
        if args.config_anime:
            return Path(args.config_anime).expanduser().resolve()
        return (base.parent / "autoProcess.anime.ini").resolve()
    cfg_dir = base.parent

    def candidate_or_default(explicit: str | None, default_name: str) -> Path:
        if explicit:
            return Path(explicit).expanduser().resolve()
        return (cfg_dir / default_name).resolve()

    target = args.platform_target
    if target == "auto":
        target = detect_platform()  # encodes a test frame with each GPU encoder (modes.py)
        print(f"[{ts()}] Plataforma automatica: {target}", flush=True)

    if target == "macos":
        return candidate_or_default(args.config_macos, "autoProcess.macos.ini")
    if target == "nvidia":
        return candidate_or_default(args.config_nvidia, "autoProcess.nvidia.ini")
    if target == "rtx3070":
        return candidate_or_default(args.config_rtx3070, "autoProcess.rtx3070.ini")
    if target == "qsv":
        return candidate_or_default(args.config_qsv, "autoProcess.qsv.ini")
    if target == "qsv-fast":
        return candidate_or_default(args.config_qsv_fast, "autoProcess.qsv.fast.ini")
    if target == "qsv-quality":
        return candidate_or_default(args.config_qsv_quality, "autoProcess.qsv.quality.ini")
    if target == "amd":
        return candidate_or_default(args.config_amd, "autoProcess.amd.ini")
    if target == "bc250":
        return candidate_or_default(args.config_bc250, "autoProcess.bc250.ini")
    if target == "cpu":
        return candidate_or_default(args.config_cpu, "autoProcess.cpu.ini")

    return base


def iter_videos(input_path: Path, recursive: bool) -> Iterable[Path]:
    if input_path.is_file():
        if input_path.suffix.lower() in VIDEO_EXTENSIONS:
            yield input_path
        return

    if not input_path.is_dir():
        return

    iterator = input_path.rglob("*") if recursive else input_path.glob("*")
    for item in iterator:
        if item.is_file() and item.suffix.lower() in VIDEO_EXTENSIONS:
            yield item


def find_related_files(input_file: Path, extensions: set[str] = RELATED_FILE_EXTENSIONS) -> list[Path]:
    """Find side-car files (subtitles, etc.) that share the video's base name.

    SMA's external-subtitle scanner only picks up files whose name starts with
    the video file name (without extension). We mirror that rule here.
    """
    if not input_file.parent.is_dir():
        return []

    base_name = input_file.stem
    found: list[Path] = []
    for candidate in input_file.parent.iterdir():
        if (
            candidate.is_file()
            and candidate.suffix.lower() in extensions
            and candidate.name.lower().startswith(base_name.lower())
        ):
            found.append(candidate)
    return sorted(found)


def subtitle_as_utf8(data: bytes) -> bytes | None:
    """Return the subtitle re-encoded as UTF-8, or None if it already is.

    ffmpeg reads text subtitles only as UTF-8. A Windows-1252 .srt made SMA's
    isImageBasedSubtitle() test fail, so it mapped the text to dvdsub and the
    whole conversion failed (or ffmpeg dropped the lines / aborted mid-encode
    with "Decode error rate exceeds maximum").
    """
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16").encode("utf-8")
        except UnicodeDecodeError:
            return None
    try:
        data.decode("utf-8")
        return None
    except UnicodeDecodeError:
        pass
    try:
        text = data.decode("cp1252")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    return text.encode("utf-8")


def copy_related_files(
    input_file: Path,
    dest_dir: Path,
    extensions: set[str] = RELATED_FILE_EXTENSIONS,
) -> list[Path]:
    """Copy related side-car files next to the staged video file.

    Text subtitles are written as UTF-8 in the copy; the source is never changed.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    for source in find_related_files(input_file, extensions):
        dest = dest_dir / source.name
        if dest.exists():
            continue
        try:
            shutil.copy2(source, dest)
            copied.append(dest)
        except Exception:
            continue
        _subtitle_copy_to_utf8(dest)
    return copied


def _subtitle_copy_to_utf8(dest: Path) -> None:
    """Rewrite a staged text subtitle as UTF-8 (ffmpeg reads text subs only as UTF-8)."""
    if dest.suffix.lower() not in TEXT_SUBTITLE_EXTENSIONS:
        return
    try:
        converted = subtitle_as_utf8(dest.read_bytes())
        if converted is not None:
            dest.write_bytes(converted)
            print(f"[{ts()}] Legenda convertida para UTF-8: {dest.name}")
    except Exception as exc:
        print(f"[{ts()}] Aviso: nao converteu {dest.name} para UTF-8: {exc}")


def remote_related_files(remote_video: str, dest_dir: Path,
                         extensions: set[str] = RELATED_FILE_EXTENSIONS) -> list[Path]:
    """Side-car files of a video read via rclone (the mount does not show its folder): same name rule as
    find_related_files, listed and downloaded with rclone."""
    folder, _, video_name = remote_video.rpartition("/")
    if not folder:
        folder, _, video_name = remote_video.partition(":")
        folder += ":"
    stem = Path(video_name).stem.lower()
    proc = subprocess.run([RCLONE_BIN, "lsf", "--files-only", folder], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        print(f"[{ts()}] Aviso: nao listou legendas externas via rclone (exit {proc.returncode})")
        return []
    dest_dir.mkdir(parents=True, exist_ok=True)
    sep = "" if folder.endswith((":", "/")) else "/"
    copied: list[Path] = []
    for name in sorted(n.strip() for n in proc.stdout.splitlines()):
        if (not name or name == video_name or Path(name).suffix.lower() not in extensions
                or not name.lower().startswith(stem)):
            continue
        dest = dest_dir / name
        if dest.exists():
            continue
        try:
            _rclone_copy(f"{folder}{sep}{name}", dest, "Legenda externa via rclone", quiet=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[{ts()}] Aviso: nao baixou a legenda externa {name}: {exc}")
            continue
        copied.append(dest)
        _subtitle_copy_to_utf8(dest)
    return copied


@dataclass
class RunResult:
    input_file: Path
    log_file: Path
    elapsed_seconds: int
    exit_code: int
    output_file: Path | None = None
    original_size_bytes: int = 0
    output_size_bytes: int = 0
    result_json: dict | None = None


def has_internal_failure(lines: list[str]) -> bool:
    for line in lines:
        if any(pattern in line for pattern in FAILURE_PATTERNS):
            return True
    return False


# Intel QSV encoder errors that come and go: the same file fails at a different point each time, or
# converts fine when run again (seen on sources with closed captions in the video, issue #10).
QSV_TRANSIENT_RE = re.compile(r"_qsv @ [^\]]*\].*(device failed|Invalid FrameType)", re.IGNORECASE)
QSV_RETRIES = 1


def is_transient_encoder_failure(lines: list[str]) -> bool:
    return any(QSV_TRANSIENT_RE.search(line) for line in lines)


def is_important_screen_line(line: str) -> bool:
    return any(pattern in line for pattern in IMPORTANT_SCREEN_PATTERNS)


def extract_last_json_block(lines: list[str]) -> dict | None:
    starts = [idx for idx, line in enumerate(lines) if line.strip().startswith("{")]
    for start in reversed(starts):
        depth = 0
        block: list[str] = []
        for line in lines[start:]:
            block.append(line)
            depth += line.count("{")
            depth -= line.count("}")
            if depth == 0 and block:
                text = "\n".join(block).strip()
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict) and "options" in parsed:
                        return parsed
                except json.JSONDecodeError:
                    break
    return None


def format_mb(size_bytes: int) -> str:
    if size_bytes <= 0:
        return "0.00 MB"
    return f"{(size_bytes / (1024 * 1024)):.2f} MB"


def summarize_streams(streams: list[dict]) -> list[str]:
    out: list[str] = []
    for idx, stream in enumerate(streams, start=1):
        codec = stream.get("codec") or stream.get("codec_name") or "?"
        lang = stream.get("language") or stream.get("tags", {}).get("language") or "und"
        out.append(f"Faixa {idx}: codec={codec}, idioma={lang}")
    if not out:
        out.append("Nenhuma faixa encontrada")
    return out


def format_duration(seconds: int | float) -> str:
    mm, ss = divmod(int(max(seconds, 0)), 60)
    return f"{mm} minutos e {ss} segundos"


def build_screen_summary(
    result_json: dict | None,
    elapsed_seconds: int,
    input_size: int = 0,
    output_size: int = 0,
    copy_seconds: int | None = None,
    move_seconds: int | None = None,
    total_seconds: int | None = None,
) -> list[str]:
    now = datetime.now()

    audio_lines: list[str] = ["Nenhuma faixa encontrada"]
    subtitle_lines: list[str] = ["Nenhuma faixa encontrada"]

    if result_json:
        options = result_json.get("options", {}) if isinstance(result_json.get("options"), dict) else {}
        audio_lines = summarize_streams(options.get("audio", []))
        subtitle_lines = summarize_streams(options.get("subtitle", []))

    if total_seconds is None:
        total_seconds = elapsed_seconds + (copy_seconds or 0) + (move_seconds or 0)

    lines = [
        "",
        "Log (console):",
        f"Conversao realizada em: {now.strftime('%d/%m/%Y as %H:%M:%S')}",
    ]
    if copy_seconds is not None:
        lines.append(f"Tempo copia para local: {format_duration(copy_seconds)}")
    lines.append(f"Tempo conversao: {format_duration(elapsed_seconds)}")
    if move_seconds is not None:
        lines.append(f"Tempo mover para origem: {format_duration(move_seconds)}")
    lines.extend([
        f"Tempo total: {format_duration(total_seconds)}",
        f"Tamanho original: {format_mb(input_size)}",
        f"Tamanho otimizado: {format_mb(output_size)}",
        "",
        "Audio convertido:",
    ])
    lines.extend(audio_lines)
    lines.append("")
    lines.append("Legendas convertidas:")
    lines.extend(subtitle_lines)
    return lines


def emit_run_summary(
    result: RunResult,
    copy_seconds: int | None = None,
    move_seconds: int | None = None,
    total_seconds: int | None = None,
) -> None:
    """Print the per-file summary and append it to the run log file."""
    summary = build_screen_summary(
        result.result_json,
        result.elapsed_seconds,
        input_size=result.original_size_bytes,
        output_size=result.output_size_bytes,
        copy_seconds=copy_seconds,
        move_seconds=move_seconds,
        total_seconds=total_seconds,
    )
    for line in summary:
        print(line)
    try:
        with result.log_file.open("a", encoding="utf-8") as lf:
            for line in summary:
                lf.write(f"{line}\n")
    except OSError:
        pass


def clean_title(raw: str) -> str:
    raw = raw.replace("'", "").replace("’", "")
    raw = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    dotted = re.sub(r"[^A-Za-z0-9]+", ".", raw)
    dotted = re.sub(r"\.{2,}", ".", dotted)
    return dotted.strip(".") or "Unknown"


def parse_episode_name(source_name: str) -> tuple[str, str, str, str]:
    stem = Path(source_name).stem
    m = re.search(r"(?i)^(?P<series>.*?)[\s._-]*S(?P<s>\d+)E(?P<e>\d+)(?P<rest>.*)$", stem)
    if not m:
        return clean_title(stem), "00", "00", "Episode"

    series_raw = m.group("series")
    # Drop trailing year patterns like "(2005)" or "- 2005" from series name.
    series_raw = re.sub(r"[\s._-]*\(?\d{4}\)?\s*$", "", series_raw)
    series_raw = re.sub(r"[\s._-]+$", "", series_raw)
    series = clean_title(series_raw)
    season = f"{int(m.group('s')):02d}"
    episode = f"{int(m.group('e')):02d}"
    rest = m.group("rest").strip(" ._-")
    tokens: list[str] = []
    for t in re.split(r"[\s._-]+", rest):
        if not t:
            continue
        if re.fullmatch(r"\d{3,4}p", t.lower()) or t.upper() in {"AMZN", "WEB", "DL", "WEB-DL", "WEBDL", "H264", "X264", "H265", "X265"}:
            break
        tokens.append(t)
    ep_title = clean_title(" ".join(tokens) if tokens else "Episode")
    return series, season, episode, ep_title


@lru_cache(maxsize=128)
def tvmaze_show_id_from_tvdb(tvdbid: str) -> int | None:
    url = f"https://api.tvmaze.com/lookup/shows?thetvdb={tvdbid}"
    req = Request(url, headers={"User-Agent": "run_sma_series/1.0"})
    try:
        with urlopen(req, timeout=6) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except (URLError, TimeoutError, ValueError):
        return None
    show_id = payload.get("id") if isinstance(payload, dict) else None
    return int(show_id) if isinstance(show_id, int) else None


@lru_cache(maxsize=1024)
def tvmaze_episode_title(tvdbid: str, season: str, episode: str) -> str | None:
    show_id = tvmaze_show_id_from_tvdb(tvdbid)
    if not show_id:
        return None

    url = f"https://api.tvmaze.com/shows/{show_id}/episodebynumber?season={int(season)}&number={int(episode)}"
    req = Request(url, headers={"User-Agent": "run_sma_series/1.0"})
    try:
        with urlopen(req, timeout=6) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except (URLError, TimeoutError, ValueError):
        return None

    if not isinstance(payload, dict):
        return None
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    return clean_title(name)


def detect_source_tag(name: str) -> str:
    upper = name.upper()
    provider = None
    for p in ["AMZN", "NF", "DSNP", "ATVP", "HMAX", "HULU"]:
        if p in upper:
            provider = p
            break
    if "WEB" in upper and "DL" in upper:
        return f"{provider}.WEB-DL" if provider else "WEB-DL"
    return "WEB-DL"


def video_codec_label(codec_name: str) -> str:
    c = codec_name.lower()
    if "h264" in c or "x264" in c:
        return "H.264"
    if "h265" in c or "hevc" in c or "x265" in c:
        return "H.265"
    return codec_name.upper()


def audio_codec_label(codec_name: str, channels: int | None) -> str:
    c = codec_name.lower()
    if c == "aac":
        base = "AAC"
    elif c == "ac3":
        base = "AC3"
    elif c == "eac3":
        base = "EAC3"
    else:
        base = codec_name.upper()

    mapping = {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}
    ch = mapping.get(channels or 2, f"{channels or 2}.0")
    return f"{base}{ch}"


def infer_video_label_from_name(name: str) -> str:
    upper = name.upper()
    if any(x in upper for x in ["H265", "X265", "HEVC", "H.265"]):
        return "H.265"
    return "H.264"


def infer_audio_label_from_name(name: str) -> str:
    upper = name.upper()
    m = re.search(r"(AAC|EAC3|AC3|DTS)[ ._-]?(2\.0|5\.1|7\.1)?", upper)
    if m:
        codec = m.group(1)
        layout = m.group(2) or "2.0"
        return f"{codec}{layout}"
    return "AAC2.0"


# (label, min width, min height). Scene/Sonarr convention: cropped widescreen
# (1920x800, 1920x960) is still 1080p; naming it "960p" makes Sonarr parse it
# as 720p and search for an upgrade.
_RESOLUTION_TIERS = [("2160p", 3200, 2000), ("1080p", 1700, 1000), ("720p", 1100, 700), ("576p", 700, 560)]


def standard_resolution(width: int, height: int) -> str:
    if width <= 0 and height <= 0:
        return "1080p"
    for label, min_w, min_h in _RESOLUTION_TIERS:
        if width >= min_w or height >= min_h:
            return label
    return "480p"


@dataclass
class MovieMeta:
    title: str
    year: str
    tmdbid: str | None = None


_MOVIE_FOLDER_RE = re.compile(r"^(?P<title>.+?)\s*\((?P<year>\d{4})\)\s*$")


def movie_meta_from_folder(source: Path) -> MovieMeta | None:
    """Title/year from the movie folder ``Titulo (Ano)`` (Radarr folder format)."""
    m = _MOVIE_FOLDER_RE.match(source.parent.name)
    if not m:
        return None
    return MovieMeta(title=m.group("title").strip(), year=m.group("year"))


def resolve_movie(movie: MovieMeta | None, sample: Path | None) -> MovieMeta | None:
    """Fill a movie's missing title/year from its folder (``Titulo (Ano)``)."""
    if movie is None or (movie.title and movie.year) or sample is None:
        return movie
    folder = movie_meta_from_folder(sample)
    if folder is None:
        return movie
    return MovieMeta(title=movie.title or folder.title, year=movie.year or folder.year, tmdbid=movie.tmdbid)


def sma_id_args(tvdbid: str | None, movie: MovieMeta | None) -> list[str]:
    """SMA metadata id: -tmdb for movies, -tvdb for episodes."""
    if movie is not None:
        return ["-tmdb", str(movie.tmdbid)] if movie.tmdbid else []
    return ["-tvdb", str(tvdbid)] if tvdbid else []


def release_tag(raw: str | None) -> str:
    """Normalized tag for converted file names: '' (no tag) or '-Name' ('Name' and '-Name' both work)."""
    text = str(raw or "").strip().strip("-").strip()
    return f"-{text}" if text else ""


def _release_tail(source_file: Path, result_json: dict, tag: str = "") -> str:
    """'1080p.WEB-DL.AAC2.0.H.264[.DUAL][-Tag].mkv' part shared by episodes and movies."""
    options = result_json.get("options", {}) if isinstance(result_json.get("options"), dict) else {}
    video = options.get("video", {}) if isinstance(options.get("video"), dict) else {}
    audios = options.get("audio", []) if isinstance(options.get("audio"), list) else []
    quality = standard_resolution(int(result_json.get("x") or 0), int(result_json.get("y") or 0))
    source_tag = detect_source_tag(source_file.name)
    q_title = f"{quality}.{source_tag}"

    first_audio = audios[0] if audios else {}
    audio_codec_raw = str(first_audio.get("codec", "aac"))
    video_codec_raw = str(video.get("codec", "h264"))

    if audio_codec_raw.lower() == "copy":
        a_label = infer_audio_label_from_name(source_file.name)
    else:
        a_label = audio_codec_label(audio_codec_raw, first_audio.get("channels"))

    if video_codec_raw.lower() == "copy":
        v_label = infer_video_label_from_name(source_file.name)
    else:
        v_label = video_codec_label(video_codec_raw)

    has_pt = any(str(a.get("language", "")).lower() in {"pt", "por", "pt-br", "pt_br"} for a in audios)
    dual = has_pt and len(audios) >= 2

    tail = f"{q_title}.{a_label}.{v_label}"
    if dual:
        tail += ".DUAL"
    return f"{tail}{release_tag(tag)}.mkv"


def build_release_name(source_file: Path, result_json: dict, tvdbid: str | None = None, tag: str = "") -> str:
    series, season, episode, ep_title = parse_episode_name(source_file.name)
    if ep_title == "Episode" and tvdbid:
        fetched_title = tvmaze_episode_title(tvdbid, season, episode)
        if fetched_title:
            ep_title = fetched_title
    return f"{series}.S{season}E{episode}.{ep_title}.{_release_tail(source_file, result_json, tag)}"


def build_movie_release_name(source_file: Path, result_json: dict, movie: MovieMeta, tag: str = "") -> str:
    """Titulo.(Ano).1080p.WEB-DL.AAC2.0.H.264[.DUAL][-Tag].mkv"""
    if not (movie.title and movie.year):
        return f"{clean_title(source_file.stem)}.{_release_tail(source_file, result_json, tag)}"
    return f"{clean_title(movie.title)}.({movie.year}).{_release_tail(source_file, result_json, tag)}"


def list_video_files(root: Path) -> set[Path]:
    if not root.exists():
        return set()
    out: set[Path] = set()
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS:
            out.add(p.resolve())
    return out


def place_output(current: Path, desired: Path, replace_existing: bool) -> Path:
    """Rename the SMA output to its release name. ``replace_existing`` (cloud workflow, where the
    folder is the job's own convertidos/ scratch) overwrites a leftover of an earlier attempt whose
    upload failed; elsewhere an existing file is kept and the new one gets a .vN name."""
    target = desired if replace_existing else unique_destination(desired)
    current.replace(target)
    return target


def unique_destination(path: Path) -> Path:
    if not path.exists():
        return path
    base = path.stem
    suffix = path.suffix
    for idx in range(2, 1000):
        candidate = path.with_name(f"{base}.v{idx}{suffix}")
        if not candidate.exists():
            return candidate
    return path.with_name(f"{base}.{datetime.now().strftime('%Y%m%d_%H%M%S')}{suffix}")


def resolve_output_file(
    result_json: dict | None,
    output_dir: Path,
    before_files: set[Path],
    after_files: set[Path],
) -> Path | None:
    if result_json:
        raw_output = result_json.get("output")
        if raw_output:
            candidate = Path(str(raw_output)).expanduser().resolve()
            if candidate.exists():
                return candidate

    # Only files created by this run are acceptable. Falling back to whatever
    # already sat in output_dir could rename a stale encode of another episode
    # as this one (and, with delete_original, then delete the real original).
    new_files = sorted(after_files - before_files, key=lambda p: p.stat().st_mtime, reverse=True)
    if new_files:
        return new_files[0]
    return None


def run_one(
    input_file: Path,
    python_bin: Path,
    sma_root: Path,
    config_file: Path,
    log_dir: Path,
    output_dir: Path,
    tvdbid: str | None,
    work_dir: Path,
    in_place: bool,
    keep_relative: bool,
    allow_stage_copy: bool,
    auto_mode: bool,
    force_convert: bool,
    no_delete: bool,
    options_only: bool,
    extra_args: list[str],
    clean_console: bool,
    movie: MovieMeta | None = None,
    replace_existing: bool = False,
    tag: str = "",
) -> RunResult:
    manual_py = sma_root / "manual.py"
    original_size_bytes = input_file.stat().st_size if input_file.exists() else 0

    process_input = input_file
    temp_root: Path | None = None
    if not in_place:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        temp_root = work_dir / f"{stamp}_{sanitize_name(input_file.stem)}"
        temp_root.mkdir(parents=True, exist_ok=True)
        process_input = temp_root / input_file.name
        stage_errors: list[str] = []
        try:
            os.link(input_file, process_input)
        except OSError as exc:
            stage_errors.append(f"hardlink falhou: {exc}")
            try:
                os.symlink(input_file, process_input)
            except OSError as exc2:
                stage_errors.append(f"symlink falhou: {exc2}")
                if allow_stage_copy:
                    shutil.copy2(input_file, process_input)
                else:
                    details = " | ".join(stage_errors)
                    raise RuntimeError(
                        "Nao foi possivel criar staging sem copia. "
                        "Use --allow-stage-copy para permitir fallback por copia "
                        "ou --in-place para processar direto. "
                        f"Detalhes: {details}"
                    )

        # Bring external subtitles into the staging directory so the encoder can
        # detect and embed them even when working outside the source folder.
        copied_subs = copy_related_files(input_file, process_input.parent)
        if copied_subs:
            names = ", ".join(p.name for p in copied_subs)
            print(f"[{ts()}] Legendas externas copiadas para staging: {names}")

    cmd: list[str] = [
        str(python_bin),
        str(manual_py),
        "-i",
        str(process_input),
        "-c",
        str(config_file),
        "-m",
        str(output_dir),
    ]

    cmd.extend(sma_id_args(tvdbid, movie))

    if auto_mode:
        cmd.append("-a")
    if force_convert:
        cmd.append("-fc")
    if no_delete:
        cmd.append("-nd")
    if options_only:
        cmd.append("-oo")
    if keep_relative:
        cmd.append("-pr")

    for chunk in extra_args:
        cmd.extend(shlex.split(chunk))

    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_name = f"{stamp}_{sanitize_name(input_file.name)}.log"
    log_file = log_dir / log_name

    start_ts = time.time()
    current_output: Path | None = None

    header = [
        "",
        "=" * 80,
        f"[{ts()}] Iniciando: {input_file}",
        f"[{ts()}] Log: {log_file}",
        f"[{ts()}] Comando: {' '.join(shlex.quote(x) for x in cmd)}",
        "=" * 80,
    ]

    for line in header:
        print(line)

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"  # decoded as UTF-8 below (accents in file names and titles)

    with log_file.open("w", encoding="utf-8") as lf:
        for line in header:
            lf.write(f"{line}\n")

        attempt = 0
        while True:
            attempt += 1
            before_outputs = list_video_files(output_dir)

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                cwd=str(sma_root),
            )

            internal_lines: list[str] = []
            progress_active = False
            last_progress: str | None = None

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                raw_line = raw_line.rstrip("\n")
                tagged = f"[{ts()}] {raw_line}"
                lf.write(f"{tagged}\n")
                internal_lines.append(raw_line)

                if clean_console:
                    stripped = raw_line.strip()
                    progress_match = PROGRESS_RE.match(stripped)
                    if progress_match:
                        current = progress_match.group(1)
                        if current != last_progress:
                            print(f"\r[{ts()}] Progresso: {current}%", end="", flush=True)
                            progress_active = True
                            last_progress = current
                        continue

                    if is_important_screen_line(raw_line):
                        if progress_active:
                            print("")
                            progress_active = False
                        print(tagged)
                else:
                    print(tagged)

            exit_code = proc.wait()
            proc.stdout.close()
            if progress_active:
                print("")

            if exit_code == 0 and has_internal_failure(internal_lines):
                exit_code = 2

            # SMA puts the input back after an ffmpeg error, so the same command can run again
            # without downloading anything.
            if (exit_code != 0 and attempt <= QSV_RETRIES and not options_only
                    and is_transient_encoder_failure(internal_lines) and process_input.exists()):
                retry_msg = (f"[{ts()}] Falha intermitente do encoder QSV; convertendo o mesmo arquivo "
                             f"de novo (tentativa {attempt + 1} de {QSV_RETRIES + 1})")
                print(retry_msg)
                lf.write(f"{retry_msg}\n")
                continue
            break

        elapsed = int(max(time.time() - start_ts, 0))
        trailer = [
            "-" * 80,
            f"[{ts()}] {'OK' if exit_code == 0 else f'FALHA (exit={exit_code})'}: {input_file}",
            f"[{ts()}] Duracao: {elapsed}s",
            f"[{ts()}] Log salvo: {log_file}",
            "-" * 80,
        ]

        for line in trailer:
            print(line)
            lf.write(f"{line}\n")

        result_json = extract_last_json_block(internal_lines)
        current_output: Path | None = None
        if not options_only:
            after_outputs = list_video_files(output_dir)
            current_output = resolve_output_file(result_json, output_dir, before_outputs, after_outputs)

        if exit_code == 0 and result_json and not options_only and current_output and current_output.exists():
            if movie is not None:
                desired_name = build_movie_release_name(input_file, result_json, movie, tag=tag)
            else:
                desired_name = build_release_name(input_file, result_json, tvdbid=tvdbid, tag=tag)
            desired_path = current_output.parent / desired_name
            if desired_path != current_output:
                target_path = place_output(current_output, desired_path, replace_existing)
                current_output = target_path
                msg = f"[{ts()}] Renomeado: {target_path.name}"
                print(msg)
                lf.write(f"{msg}\n")

        input_size = original_size_bytes
        output_size = current_output.stat().st_size if (not options_only and current_output and current_output.exists()) else 0

    if temp_root and temp_root.exists():
        shutil.rmtree(temp_root, ignore_errors=True)

    return RunResult(
        input_file=input_file,
        log_file=log_file,
        elapsed_seconds=elapsed,
        exit_code=exit_code,
        output_file=current_output,
        original_size_bytes=input_size,
        output_size_bytes=output_size,
        result_json=result_json,
    )


def load_runner_config(base_dir: Path) -> dict:
    """Load settings from config.ini next to the script."""
    config_path = base_dir / "config.ini"
    cfg: dict = {}
    if not config_path.is_file():
        return cfg

    parser = configparser.ConfigParser()
    parser.read(config_path, encoding="utf-8")

    if parser.has_section("Paths"):
        origin = parser.get("Paths", "origin_path", fallback="").strip()
        if origin:
            cfg["origin_path"] = Path(origin).expanduser()
        work = parser.get("Paths", "work_dir", fallback="").strip()
        if work:
            cfg["work_dir"] = Path(work).expanduser()

    if parser.has_section("Behavior"):
        cfg["delete_original"] = parser.getboolean("Behavior", "delete_original", fallback=False)
        cfg["mode"] = parser.get("Behavior", "mode", fallback="full").strip()
        cfg["platform_target"] = parser.get("Behavior", "platform_target", fallback="auto").strip()
        cfg["recursive"] = parser.getboolean("Behavior", "recursive", fallback=False)
        tvdb = parser.get("Behavior", "tvdbid", fallback="").strip()
        if tvdb:
            cfg["tvdbid"] = tvdb
        try:
            cfg["prefetch"] = parser.getint("Behavior", "prefetch", fallback=2)
        except ValueError:
            cfg["prefetch"] = 2
        skip = parser.get("Behavior", "skip_tag", fallback="").strip()
        cfg["skip_tag"] = skip
        try:
            cfg["validate_output"] = parser.getboolean("Behavior", "validate_output", fallback=True)
        except ValueError:
            cfg["validate_output"] = True

    return cfg


def already_converted(origin_file: Path, destination_dir: Path, skip_tag: str,
                      movie: MovieMeta | None = None) -> bool:
    """Return True if a converted version of origin_file already exists in destination_dir."""
    if not skip_tag:
        return False
    tag_lower = skip_tag.lower()
    if tag_lower in origin_file.stem.lower():
        # The file itself is already a converted output.
        return True
    if not destination_dir.exists():
        return False

    if movie is not None and movie.title and movie.year:
        prefix = f"{clean_title(movie.title)}.({movie.year}).".lower()
        return any(
            f.is_file() and f.suffix.lower() in VIDEO_EXTENSIONS
            and tag_lower in f.stem.lower() and f.name.lower().startswith(prefix)
            for f in destination_dir.iterdir()
        )

    episode_re = re.compile(r"(?i)S(\d+)E(\d+)")
    m = episode_re.search(origin_file.stem)
    origin_key = (int(m.group(1)), int(m.group(2))) if m else None
    # Converted outputs of files without SxxEyy are named after clean_title(stem).
    origin_title = clean_title(origin_file.stem).lower()

    for f in destination_dir.iterdir():
        if not (f.is_file() and f.suffix.lower() in VIDEO_EXTENSIONS):
            continue
        stem = f.stem.lower()
        if tag_lower not in stem:
            continue
        if origin_key is not None:
            # Compare numbers, not substrings: S01E10 must not match S01E100.
            if any((int(s), int(e)) == origin_key for s, e in episode_re.findall(stem)):
                return True
        elif origin_title and origin_title in stem:
            return True
    return False


PARTIAL_SUFFIX = ".partial"
PARTIAL_META_SUFFIX = ".partial.src"


def _source_fingerprint(src: Path) -> str:
    stat = src.stat()
    return f"{src.resolve()}|{stat.st_size}|{stat.st_mtime_ns}"


def _copy_with_progress(
    src: Path,
    dst: Path,
    label: str,
    retries: int = 5,
    retry_delay: float = 10.0,
    resume: bool = True,
    quiet: bool = False,
) -> None:
    """Copy src to dst printing percentage progress to stdout.

    ``quiet`` suppresses the percentage lines (used by background copies, so
    they do not hijack the progress bar the web UI shows for the encoder).

    Data is written to ``<dst>.partial`` and only renamed to ``dst`` once the
    copy is complete, so an interrupted copy never leaves a truncated file
    under the final name (which would otherwise look "already converted" or be
    picked up by Plex).

    Mid-copy failures (common on virtual/network drives like RaiDrive) are
    retried, resuming from the bytes already written. With ``resume=True`` a
    ``.partial`` left by a previous run is also resumed, but only when a
    fingerprint file proves it came from this exact source (path, size, mtime);
    anything else at ``dst`` or ``.partial`` is discarded, never appended to.
    """
    total_size = src.stat().st_size
    partial = dst.with_name(dst.name + PARTIAL_SUFFIX)
    meta = dst.with_name(dst.name + PARTIAL_META_SUFFIX)
    fingerprint = _source_fingerprint(src)

    copied = 0
    previous = meta.read_text(encoding="utf-8").strip() if meta.is_file() else None
    if resume and partial.is_file() and previous == fingerprint and 0 < partial.stat().st_size < total_size:
        copied = partial.stat().st_size
        print(f"[{ts()}] {label}: retomando copia parcial de {format_mb(copied)}")
    else:
        partial.unlink(missing_ok=True)
    meta.write_text(fingerprint, encoding="utf-8")

    chunk_size = 1024 * 1024  # 1 MiB
    attempt = 0
    while True:
        last_pct = -1
        try:
            with open(src, "rb") as fsrc, open(partial, "ab") as fdst:
                fsrc.seek(copied)
                while True:
                    chunk = fsrc.read(chunk_size)
                    if not chunk:
                        break
                    fdst.write(chunk)
                    copied += len(chunk)
                    pct = int(copied * 100 / total_size)
                    if not quiet and pct != last_pct and pct % 5 == 0:
                        print(f"\r[{ts()}] {label}: {pct}%", end="", flush=True)
                        last_pct = pct
            if not quiet:
                print()  # final newline after carriage-return progress
            break
        except OSError as exc:
            if not quiet:
                print()
            attempt += 1
            if attempt > retries:
                raise
            copied = partial.stat().st_size if partial.exists() else 0
            print(f"[{ts()}] {label}: erro '{exc}' - retomando de {format_mb(copied)} em {retry_delay:.0f}s (tentativa {attempt}/{retries})...")
            time.sleep(retry_delay)

    final_size = partial.stat().st_size
    if final_size != total_size:
        partial.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)
        raise OSError(f"copia incompleta: {final_size} de {total_size} bytes")
    try:
        shutil.copystat(src, partial)
    except OSError:
        pass
    os.replace(partial, dst)
    meta.unlink(missing_ok=True)
    if total_size == 0 and not quiet:
        print(f"[{ts()}] {label}: 100%")


def _move_with_progress(src: Path, dst: Path, label: str, quiet: bool = False) -> None:
    """Move src to dst printing percentage progress when a copy is involved."""
    try:
        os.replace(src, dst)
        if not quiet:
            print(f"[{ts()}] {label}: 100%")
        return
    except OSError:
        pass

    # Cross-device move: copy to <dst>.partial, atomically rename, then remove
    # the source. Never resume here: an old .partial in the library may belong
    # to a different encode of the same episode.
    _copy_with_progress(src, dst, label, resume=False, quiet=quiet)
    if src.exists():
        try:
            src.unlink()
        except Exception as exc:
            print(f"[{ts()}] AVISO: nao foi possivel remover origem apos mover: {exc}")


def _sma_original_leftovers(work_dir: Path, filename: str) -> list[Path]:
    """Files SMA creates when renaming the in-place input: <name>.original and <name>.N.original."""
    pattern = re.compile(rf"^{re.escape(filename)}(\.\d+)?\.original$", re.IGNORECASE)
    if not work_dir.is_dir():
        return []
    return [p for p in work_dir.iterdir() if p.is_file() and pattern.match(p.name)]


def _cleanup_work_files(work_dir: Path, filename: str, extra_files: list[Path] | None = None) -> None:
    """Remove work copy, any .original/.N.original leftover from SMA, and extra staged files."""
    candidates = [
        work_dir / filename,
        work_dir / (filename + PARTIAL_SUFFIX),
        work_dir / (filename + PARTIAL_META_SUFFIX),
        work_dir / (filename + PREFETCH_MARK_SUFFIX),
        *_sma_original_leftovers(work_dir, filename),
    ]
    if extra_files:
        candidates.extend(extra_files)
    for candidate in candidates:
        if candidate.exists():
            try:
                candidate.unlink()
            except Exception:
                pass


STAGES = ("download", "convert", "validate", "upload")


def emit_stage(stage: str, source: Path) -> None:
    """Tell the web UI which pipeline step the given file is in."""
    if stage not in STAGES:
        raise ValueError(f"etapa desconhecida: {stage}")
    print(f"MM_STAGE {json.dumps({'stage': stage, 'source': str(source)}, ensure_ascii=False)}", flush=True)


def emit_series_event(
    source_file: Path,
    result: RunResult | None,
    output_file: Path | None,
    tvdbid: str | None,
    status: str = "success",
    error: str | None = None,
    movie: MovieMeta | None = None,
    validation: dict | None = None,
    timings: dict | None = None,
    mode: str | None = None,
) -> None:
    series, season, episode, _title = parse_episode_name(source_file.name)
    if movie is not None:
        series, season, episode = movie.title or source_file.stem, "0", "0"
    payload = {
        "series": series.replace(".", " "),
        "season": int(season),
        "episode": int(episode),
        "tvdb_id": tvdbid,
        "status": status,
        "error": error,
        "original_bytes": result.original_size_bytes if result else (source_file.stat().st_size if source_file.exists() else 0),
        "encoded_bytes": result.output_size_bytes if result else 0,
        "source": str(source_file),
        "output": str(output_file) if output_file else None,
        "encoded_at": time.time(),
    }
    if movie is not None:
        payload.update(kind="movie", title=movie.title, year=movie.year, tmdb_id=movie.tmdbid)
    if validation is not None:
        payload["validation"] = validation
    if timings:
        payload["timings"] = {k: int(v) for k, v in timings.items() if v is not None}
    if mode:
        payload["mode"] = mode
    print(f"MM_SERIES_EVENT {json.dumps(payload, ensure_ascii=False)}", flush=True)


def video_was_copied(result_json: dict | None) -> bool:
    """True when SMA kept the source video track as it was (codec "copy" in its options)."""
    options = (result_json or {}).get("options")
    video = options.get("video") if isinstance(options, dict) else None
    return isinstance(video, dict) and video.get("codec") == "copy"


def validate_conversion(
    source: Path,
    result: RunResult,
    *,
    mode: str,
    config_file: Path,
    sidecars: list[Path],
    enabled: bool,
) -> ValidationResult | None:
    """Check the SMA output against its source before the original is touched."""
    if not enabled or not result.output_file:
        return None
    if not source.exists():
        print(f"[{ts()}] AVISO: origem nao existe mais ({source.name}); validacao pulada")
        return None
    try:
        return validate(source, result.output_file, mode=mode, profile_ini=config_file, sidecars=sidecars,
                        video_copied=video_was_copied(result.result_json))
    except Exception as exc:  # noqa: BLE001 - an unverifiable output is a failed output
        return ValidationResult(False, f"validação falhou: {exc}", {})


def validation_source(work_file: Path, origin_file: Path) -> Path:
    """The source to compare against: the local work copy (SMA renames it to <name>.original
    when converting in place), else the original in the origin folder."""
    if work_file.exists():
        return work_file
    renamed = sorted(_sma_original_leftovers(work_file.parent, work_file.name),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    return renamed[0] if renamed else origin_file


def _reject_output(result: RunResult, check: ValidationResult) -> None:
    print(f"[{ts()}] 1.2b VALIDACAO REPROVADA: {check.reason}")
    if result.output_file:
        try:
            result.output_file.unlink(missing_ok=True)
        except OSError as exc:
            print(f"[{ts()}] AVISO: nao foi possivel apagar a saida reprovada: {exc}")


def parse_file_list(raw: list) -> tuple[list[Path], dict[str, str]]:
    """--file-list entries: a path string, or {"path": ..., "rclone": "remote:path"}.

    Returns the paths and a map str(path) -> rclone source for entries that have one.
    """
    paths: list[Path] = []
    sources: dict[str, str] = {}
    for entry in raw:
        if isinstance(entry, str):
            paths.append(Path(entry))
        elif isinstance(entry, dict) and entry.get("path"):
            path = Path(str(entry["path"]))
            paths.append(path)
            if entry.get("rclone"):
                sources[str(path)] = str(entry["rclone"])
    return paths, sources


def reconvert_paths(raw: list) -> set[str]:
    """str(path) of the --file-list entries marked {"reconvert": true}: a queued reconversion of a file whose
    broken tagged output may still show next to it (stale mount listing), so it must not be skipped."""
    return {str(Path(str(e["path"]))) for e in raw
            if isinstance(e, dict) and e.get("path") and e.get("reconvert")}


def _rclone_copy(src: str, dst: Path, label: str, quiet: bool = False) -> None:
    """Download an rclone remote file to dst (via dst.partial), echoing rclone's stats lines.

    quiet=True (background pre-download) keeps the stats out of the log: the UI reads
    any "NN%" line as the job's progress.
    """
    partial = dst.with_name(dst.name + PARTIAL_SUFFIX)
    partial.unlink(missing_ok=True)
    dst.unlink(missing_ok=True)
    cmd = [RCLONE_BIN, "copyto", src, str(partial), "--stats", "5s", "--stats-one-line",
           "--stats-log-level", "NOTICE", "--retries", "5", "--low-level-retries", "20"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    tail: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.strip()
        if not line or "client_id" in line or "Time may be set wrong" in line:
            continue
        tail = (tail + [line])[-5:]
        if not quiet:
            print(f"[{ts()}] {label}: {line}", flush=True)
    code = proc.wait()
    if code != 0 or not partial.is_file():
        partial.unlink(missing_ok=True)
        raise RuntimeError(f"rclone copyto falhou (exit {code}): {' | '.join(tail)[-300:]}")
    partial.replace(dst)


# Windows MAX_PATH (260 with the terminating NUL) applies to the RaiDrive mount: the server
# has LongPathsEnabled = 0, so "<long episode name>.mkv.partial.src" next to the original
# failed with "No such file or directory" even though the final name fit.
MAX_MOUNT_PATH = 259


def mount_path_too_long(dest: Path) -> bool:
    """True when writing dest on the mount would exceed MAX_PATH (with the temp-file suffixes)."""
    return len(str(dest)) + len(PARTIAL_META_SUFFIX) > MAX_MOUNT_PATH


def remote_sibling(remote_src: str, name: str) -> str:
    """rclone path of ``name`` in the same Drive folder as ``remote_src``."""
    folder = remote_src.rsplit("/", 1)[0] if "/" in remote_src else remote_src.split(":", 1)[0] + ":"
    return f"{folder}/{name}" if not folder.endswith(":") else f"{folder}{name}"


def remote_upload_target(origin_file: Path, remote_src: str | None, name: str) -> str | None:
    """Where to upload the result with rclone, or None to use the mount.

    The RaiDrive mount can keep a stale listing for a long time: for a new series even the
    folder is missing, so writing next to the original fails. When the original's folder
    is not on the mount, or the result's path there is too long for Windows, the result
    goes next to the original on the Drive (needs its rclone path)."""
    if not remote_src:
        return None
    if origin_file.parent.is_dir() and not mount_path_too_long(origin_file.parent / name):
        return None
    return remote_sibling(remote_src, name)


def _rclone_upload(local: Path, remote_dst: str, label: str) -> None:
    """Move a local file to the Drive with rclone moveto (removes the local file)."""
    cmd = [RCLONE_BIN, "moveto", str(local), remote_dst, "--retries", "5", "--low-level-retries", "20"]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        tail = " | ".join(l.strip() for l in (proc.stderr or "").splitlines()[-5:] if l.strip())
        raise RuntimeError(f"rclone moveto falhou (exit {proc.returncode}): {tail[-300:]}")


def _remove_leftovers(work_dir: Path, filename: str) -> None:
    """Remove .original/.N.original leftovers from an interrupted previous run."""
    for leftover in _sma_original_leftovers(work_dir, filename):
        try:
            leftover.unlink()
            print(f"[{ts()}] Removida sobra de execucao anterior: {leftover.name}")
        except OSError as exc:
            print(f"[{ts()}] AVISO: nao foi possivel remover sobra {leftover.name}: {exc}")


def _prefetch_mark(work_dir: Path, origin_file: Path) -> Path:
    return work_dir / (origin_file.name + PREFETCH_MARK_SUFFIX)


def _kept_prefetch(work_dir: Path, origin_file: Path) -> bool:
    """True if a complete pre-download of origin_file from an earlier (stopped) job is in work_dir.
    When the mount shows the original, its size must match (an upgrade may reuse the name)."""
    mark, copy = _prefetch_mark(work_dir, origin_file), work_dir / origin_file.name
    try:
        expected = int(mark.read_text(encoding="utf-8").strip())
        size = copy.stat().st_size
    except (OSError, ValueError):
        return False
    if size != expected:
        return False
    try:
        if origin_file.exists() and origin_file.stat().st_size != size:
            return False
    except OSError:
        pass
    return True


def _drop_prefetch_mark(work_dir: Path, origin_file: Path) -> None:
    try:
        _prefetch_mark(work_dir, origin_file).unlink(missing_ok=True)
    except OSError:
        pass


def _remove_stale_prefetch(work_dir: Path, max_age: float = PREFETCH_KEEP_SECONDS) -> None:
    """Delete kept pre-downloads (and their marks) older than max_age: their batch was never resumed."""
    now = time.time()
    for mark in work_dir.glob("*" + PREFETCH_MARK_SUFFIX):
        try:
            if now - mark.stat().st_mtime < max_age:
                continue
            copy = mark.with_name(mark.name[: -len(PREFETCH_MARK_SUFFIX)])
            copy.unlink(missing_ok=True)
            mark.unlink(missing_ok=True)
            print(f"[{ts()}] Removido pre-download antigo nao usado: {copy.name}")
        except OSError as exc:
            print(f"[{ts()}] AVISO: nao foi possivel remover pre-download antigo {mark.name}: {exc}")


# Batch stopping: a pre-download whose file did not grow for this long is abandoned (hung read).
PREFETCH_STALL_SECONDS = 180


class _Prefetcher:
    """Downloads upcoming episodes into work_dir in background threads.

    Google Drive throttles each file to ~23 MB/s but different files download
    in parallel, so fetching the next episodes while the current one encodes
    takes the copy step out of the critical path.
    """

    def __init__(self, work_dir: Path, depth: int) -> None:
        self.work_dir = work_dir
        self.depth = max(0, depth)
        self._jobs: dict[Path, tuple[threading.Thread, dict]] = {}

    def start(self, origin_file: Path, remote: str | None = None) -> None:
        """Pre-download origin_file; with ``remote`` it is fetched via rclone (mount not showing it)."""
        if self.depth <= 0 or origin_file in self._jobs:
            return
        if _kept_prefetch(self.work_dir, origin_file):
            print(f"[{ts()}] Pre-download ja existe (lote retomado): {origin_file.name}")
            return
        try:
            size = 0 if remote else origin_file.stat().st_size
            free = shutil.disk_usage(self.work_dir).free
        except OSError as exc:
            print(f"[{ts()}] Pre-download ignorado ({origin_file.name}): {exc}")
            return
        reserved = sum(st["size"] for t, st in self._jobs.values() if t.is_alive())
        if free - reserved - size < PREFETCH_FREE_MARGIN_BYTES:
            print(f"[{ts()}] Pre-download adiado (pouco espaco livre em {self.work_dir}): {origin_file.name}")
            return
        _remove_leftovers(self.work_dir, origin_file.name)
        state: dict = {"size": size, "error": None, "seconds": None, "remote": remote}
        thread = threading.Thread(target=self._run, args=(origin_file, state), daemon=True)
        self._jobs[origin_file] = (thread, state)
        how = "via rclone" if remote else format_mb(size)
        print(f"[{ts()}] Pre-download em segundo plano: {origin_file.name} ({how})")
        thread.start()

    def _run(self, origin_file: Path, state: dict) -> None:
        start = time.time()
        try:
            dst = self.work_dir / origin_file.name
            if state.get("remote"):
                _rclone_copy(state["remote"], dst, "Pre-download rclone", quiet=True)
                state["size"] = dst.stat().st_size
            else:
                _copy_with_progress(origin_file, dst, "Pre-download", quiet=True)
            _prefetch_mark(self.work_dir, origin_file).write_text(str(dst.stat().st_size), encoding="utf-8")
            elapsed = max(time.time() - start, 0.001)
            state["seconds"] = int(elapsed)
            speed = state["size"] / (1024 * 1024) / elapsed
            print(f"[{ts()}] Pre-download pronto: {origin_file.name} ({format_duration(elapsed)}, {speed:.1f} MB/s)")
        except Exception as exc:  # noqa: BLE001 - reported and retried in foreground
            state["error"] = exc
            print(f"[{ts()}] AVISO: pre-download falhou ({origin_file.name}): {exc}")

    def wait(self, origin_file: Path) -> bool:
        """Block until origin_file's pre-download ends. True if it is ready in work_dir."""
        job = self._jobs.pop(origin_file, None)
        if not job:
            return False
        thread, state = job
        if thread.is_alive():
            print(f"[{ts()}] Aguardando pre-download terminar...")
            thread.join()
        return state["error"] is None and (self.work_dir / origin_file.name).is_file()

    def _join_while_moving(self, origin_file: Path, thread: threading.Thread, stall_seconds: float) -> bool:
        """Wait for a download while its file keeps growing. False if it stopped moving for
        ``stall_seconds`` (a read hung on the virtual drive): the thread is left behind."""
        partial = self.work_dir / (origin_file.name + PARTIAL_SUFFIX)
        last_size, last_change = -1, time.monotonic()
        while thread.is_alive():
            thread.join(min(5.0, max(stall_seconds / 4, 0.05)))
            try:
                size = partial.stat().st_size
            except OSError:
                size = -1
            now = time.monotonic()
            if size != last_size:
                last_size, last_change = size, now
            elif now - last_change >= stall_seconds:
                return False
        return True

    def keep(self, stall_seconds: float = PREFETCH_STALL_SECONDS) -> None:
        """Batch stopped early: let the pending downloads finish and leave them in work_dir (with their mark)
        for the job that resumes the batch; a download that failed is deleted. A download that stopped
        moving is not waited for: its .partial stays and the next job resumes or restarts it."""
        for origin_file, (thread, state) in list(self._jobs.items()):
            if thread.is_alive():
                print(f"[{ts()}] Aguardando pre-download terminar: {origin_file.name}")
                if not self._join_while_moving(origin_file, thread, stall_seconds):
                    print(f"[{ts()}] AVISO: pre-download parado ha {int(stall_seconds)}s, seguindo sem ele: "
                          f"{origin_file.name}")
                    continue
            if state["error"] is None and _kept_prefetch(self.work_dir, origin_file):
                print(f"[{ts()}] Pre-download mantido para quando o lote continuar: {origin_file.name}")
                continue
            try:
                (self.work_dir / origin_file.name).unlink(missing_ok=True)
            except OSError as exc:
                print(f"[{ts()}] AVISO: nao foi possivel apagar pre-download {origin_file.name}: {exc}")
            _drop_prefetch_mark(self.work_dir, origin_file)
            _remove_leftovers(self.work_dir, origin_file.name)
        self._jobs.clear()


def run_cloud_workflow(
    origin_path: Path | None,
    work_dir: Path,
    delete_original: bool,
    python_bin: Path,
    sma_root: Path,
    config_file: Path,
    log_dir: Path,
    tvdbid: str | None,
    recursive: bool,
    force_convert: bool,
    auto_mode: bool,
    options_only: bool,
    extra_args: list[str],
    clean_console: bool,
    skip_tag: str = "",
    file_list: list[Path] | None = None,
    prefetch: int = 2,
    rclone_sources: dict[str, str] | None = None,
    reconvert: set[str] | None = None,
    movie: MovieMeta | None = None,
    mode: str = "full",
    validate: bool = True,
    stop_file: Path | None = None,
) -> tuple[int, int, int, int]:
    """
    Cloud workflow (one conversion at a time, I/O overlapped):
      1.1 Copy original to work_dir (the next ``prefetch`` episodes are
          downloaded in background while the current one converts)
      1.2 Convert + rename in work_dir/convertidos
      1.3 Delete work copy (+ .original if SMA created)
      1.4 Move converted to origin folder (in background, while the next
          episode converts; one upload at a time)
      1.5 Delete original in origin if delete_original=True

    If file_list is provided, only those files are processed instead of
    scanning origin_path. The converted file is moved back to each file's
    parent directory.

    If ``stop_file`` appears, the batch stops before the next episode (the current one
    finishes, upload included); the finished pre-downloads stay in work_dir for the job that
    resumes the batch (``_kept_prefetch``).
    """
    # Files the mount does not show yet but rclone can read from the Drive.
    remote_src: dict[Path, str] = {}
    # rclone path of every original that has one (visible on the mount or not): used to
    # upload the result when the mount cannot take it (path too long, mount write failed).
    remote_home: dict[Path, str] = {}
    forced: set[Path] = set()  # reconversions: not skipped for a converted (tagged) file next to them
    if file_list:
        chosen: set[Path] = set()
        for p in file_list:
            resolved = p.expanduser().resolve()
            if str(p) in (reconvert or set()):
                forced.add(resolved)
            if resolved.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            src = (rclone_sources or {}).get(str(p))
            if src:
                remote_home[resolved] = src
            if resolved.is_file():
                chosen.add(resolved)
            elif src:
                chosen.add(resolved)
                remote_src[resolved] = src
        files = sorted(chosen)
    else:
        files = sorted(iter_videos(origin_path, recursive))
    if not files:
        location = origin_path if origin_path else (file_list[0].parent if file_list else "origem desconhecida")
        print(f"Nenhum arquivo encontrado em: {location}")
        return 0, 0, 0, 0

    total = len(files)
    counts = {"ok": 0, "fail": 0}
    skipped = 0

    print(f"Total de arquivos: {total}")
    print(f"MM_JOB_TOTAL {json.dumps({'total': total})}", flush=True)

    todo: list[Path] = []
    for origin_file in files:
        if origin_file in forced and skip_tag.lower() not in origin_file.stem.lower():
            print(f"[{ts()}] Reconversao pedida: {origin_file.name} (ignora convertido anterior ao lado)")
            todo.append(origin_file)
        elif already_converted(origin_file, origin_file.parent, skip_tag, movie=movie):
            print(f"[{ts()}] PULANDO (ja convertido com tag '{skip_tag}'): {origin_file.name}")
            print(f"MM_JOB_EVENT {json.dumps({'status': 'skipped'})}", flush=True)
            skipped += 1
        else:
            todo.append(origin_file)

    emit_event = functools.partial(emit_series_event, mode=mode)
    work_dir.mkdir(parents=True, exist_ok=True)
    conv_output_dir = work_dir / "convertidos"
    conv_output_dir.mkdir(parents=True, exist_ok=True)

    _remove_stale_prefetch(work_dir)
    prefetcher = _Prefetcher(work_dir, 0 if options_only else prefetch)
    if prefetcher.depth:
        print(f"[{ts()}] Pre-download ativo: ate {prefetcher.depth} episodio(s) a frente")
    upload: dict | None = None

    def upload_worker(job: dict) -> None:
        origin_file: Path = job["origin_file"]
        result: RunResult = job["result"]
        dest = origin_file.parent / result.output_file.name
        emit_stage("upload", origin_file)
        move_start = time.time()
        home = remote_home.get(origin_file)
        remote_dest = remote_upload_target(origin_file, home, dest.name)
        try:
            if remote_dest:
                reason = ("caminho longo demais para o Windows" if origin_file.parent.is_dir()
                          else "pasta ainda nao aparece no Y:")
                with _PRINT_LOCK:
                    print(f"[{ts()}] 1.4 {reason}; enviando via rclone: {remote_dest}")
                _rclone_upload(result.output_file, remote_dest, "1.4 rclone")
            else:
                try:
                    _move_with_progress(result.output_file, dest, "1.4 Movendo para origem", quiet=True)
                except OSError as exc:
                    if not home or not result.output_file.exists():
                        raise
                    remote_dest = remote_sibling(home, dest.name)
                    with _PRINT_LOCK:
                        print(f"[{ts()}] 1.4 Envio pelo Y: falhou ({exc}); enviando via rclone: {remote_dest}")
                    for leftover in (dest.with_name(dest.name + PARTIAL_SUFFIX),
                                     dest.with_name(dest.name + PARTIAL_META_SUFFIX)):
                        try:
                            leftover.unlink(missing_ok=True)
                        except OSError:
                            pass
                    _rclone_upload(result.output_file, remote_dest, "1.4 rclone")
        except Exception as exc:  # noqa: BLE001
            move_seconds = int(time.time() - move_start)
            with _PRINT_LOCK:
                print(f"[{ts()}] ERRO ao mover para origem ({origin_file.name}): {exc}")
                emit_run_summary(result, copy_seconds=job["copy_seconds"], move_seconds=move_seconds)
                emit_event(origin_file, result, None, tvdbid, movie=movie, status="failed", error=f"Movimentação: {exc}")
            job["ok"] = False
            return
        move_seconds = int(time.time() - move_start)

        with _PRINT_LOCK:
            print(f"[{ts()}] 1.4 Enviado para origem em {format_duration(move_seconds)}: {dest}")
            emit_event(origin_file, result, dest, tvdbid, movie=movie, validation=job.get("validation"),
                       timings=dict(job.get("timings") or {}, upload=move_seconds))
            if delete_original and origin_file.exists():
                print(f"[{ts()}] 1.5 Deletando original: {origin_file.name}")
                try:
                    origin_file.unlink()
                    print(f"[{ts()}] Original deletado.")
                except Exception as exc:  # noqa: BLE001
                    print(f"[{ts()}] AVISO: nao foi possivel deletar original: {exc}")
            emit_run_summary(
                result,
                copy_seconds=job["copy_seconds"],
                move_seconds=move_seconds,
                total_seconds=int(time.time() - job["episode_start"]),
            )
        job["ok"] = True

    def finish_upload() -> None:
        nonlocal upload
        if upload is None:
            return
        thread: threading.Thread = upload["thread"]
        if thread.is_alive():
            print(f"[{ts()}] Aguardando envio anterior terminar...")
            thread.join()
        counts["ok" if upload.get("ok") else "fail"] += 1
        upload = None

    def stop_requested() -> bool:
        return bool(stop_file) and stop_file.exists()

    stopped = False
    try:
        for index, origin_file in enumerate(todo):
            if index > 0 and stop_requested():
                left = len(todo) - index
                print(f"\n[{ts()}] Lote interrompido a pedido (item com prioridade): "
                      f"{left} arquivo(s) nao iniciados voltam para a fila e o lote continua depois dele")
                stopped = True
                break
            print(f"\n[{ts()}] {'=' * 60}")
            print(f"[{ts()}] Arquivo: {origin_file.name}")

            episode_start = time.time()
            work_file = work_dir / origin_file.name

            # 1.1 Copiar original para workdir (ou usar o pre-download)
            size_mb = format_mb(origin_file.stat().st_size) if origin_file.exists() else "?"
            emit_stage("download", origin_file)
            copy_start = time.time()
            if prefetcher.wait(origin_file):
                print(f"[{ts()}] 1.1 Ja baixado em segundo plano ({size_mb})")
                _drop_prefetch_mark(work_dir, origin_file)
            elif _kept_prefetch(work_dir, origin_file):
                print(f"[{ts()}] 1.1 Ja baixado por um job anterior deste lote ({size_mb})")
                _drop_prefetch_mark(work_dir, origin_file)
            elif origin_file in remote_src and not origin_file.exists():
                _remove_leftovers(work_dir, origin_file.name)
                print(f"[{ts()}] 1.1 Baixando direto do Drive via rclone (o Y: ainda nao mostra o arquivo)...")
                try:
                    _rclone_copy(remote_src[origin_file], work_file, "1.1 rclone")
                except Exception as exc:  # noqa: BLE001
                    print(f"[{ts()}] ERRO ao baixar via rclone: {exc}")
                    emit_event(origin_file, None, None, tvdbid, movie=movie, status="failed", error=f"Cópia (rclone): {exc}")
                    counts["fail"] += 1
                    continue
            else:
                _remove_leftovers(work_dir, origin_file.name)
                _drop_prefetch_mark(work_dir, origin_file)
                print(f"[{ts()}] 1.1 Copiando para workdir ({size_mb})...")
                try:
                    _copy_with_progress(origin_file, work_file, "1.1 Copiando para workdir")
                except Exception as exc:  # noqa: BLE001
                    print(f"[{ts()}] ERRO ao copiar: {exc}")
                    emit_event(origin_file, None, None, tvdbid, movie=movie, status="failed", error=f"Cópia: {exc}")
                    counts["fail"] += 1
                    continue
            copy_seconds = int(time.time() - copy_start)

            # Baixar os proximos episodios enquanto este converte.
            for upcoming in ([] if stop_requested() else todo[index + 1:index + 1 + prefetcher.depth]):
                remote = remote_src.get(upcoming) if not upcoming.exists() else None
                prefetcher.start(upcoming, remote)

            # 1.1a Copiar legendas externas para workdir para que o encoder possa embuti-las
            copied_subs = copy_related_files(origin_file, work_dir)
            if not copied_subs and remote_home.get(origin_file) and (
                    origin_file in remote_src or not origin_file.parent.is_dir()):
                # the mount does not show the folder: the .srt next to the video on the Drive comes via rclone
                copied_subs = remote_related_files(remote_home[origin_file], work_dir)
            if copied_subs:
                names = ", ".join(p.name for p in copied_subs)
                print(f"[{ts()}] Legendas externas copiadas para workdir: {names}")

            # 1.1b Pre-checagem: legenda externa mais longa que o video falha aqui, e legendas internas que o
            # ffmpeg nao le (WebVTT S_TEXT/WEBVTT) viram .vtt externos via MKVToolNix
            try:
                pre = check_before_convert(work_file, copied_subs, config_file)
            except Exception as exc:  # noqa: BLE001
                print(f"[{ts()}] Aviso: pre-checagem nao rodou: {exc}")
                pre = None
            if pre is not None and pre.extracted:
                copied_subs = copied_subs + pre.extracted
                names = ", ".join(p.name for p in pre.extracted)
                print(f"[{ts()}] Legendas extraidas com MKVToolNix: {names}")
            if pre is not None and pre.problem:
                print(f"[{ts()}] 1.1b PRE-CHECAGEM REPROVADA: {pre.problem}")
                _cleanup_work_files(work_dir, origin_file.name, copied_subs)
                emit_event(origin_file, None, None, tvdbid, movie=movie, status="failed",
                           error=f"Pré-checagem: {pre.problem}", timings={"download": copy_seconds})
                counts["fail"] += 1
                continue

            # 1.2 Converter e renomear
            emit_stage("convert", origin_file)
            print(f"[{ts()}] 1.2 Iniciando conversao...")
            result = run_one(
                input_file=work_file,
                python_bin=python_bin,
                sma_root=sma_root,
                config_file=config_file,
                log_dir=log_dir,
                output_dir=conv_output_dir,
                tvdbid=tvdbid,
                movie=movie,
                replace_existing=True,  # convertidos/ is this job's scratch
                tag=skip_tag,
                work_dir=work_dir / "_staging",
                in_place=True,
                keep_relative=False,
                allow_stage_copy=False,
                auto_mode=auto_mode,
                force_convert=force_convert,
                no_delete=True,
                options_only=options_only,
                extra_args=extra_args,
                clean_console=clean_console,
            )

            # 1.2b Validar a saida contra a copia local da origem (antes de limpar o workdir)
            check: ValidationResult | None = None
            validate_seconds = None
            if result.exit_code == 0 and not options_only and result.output_file and result.output_file.exists():
                emit_stage("validate", origin_file)
                print(f"[{ts()}] 1.2b Validando saida...")
                validate_start = time.time()
                check = validate_conversion(validation_source(work_file, origin_file), result, mode=mode, config_file=config_file,
                                            sidecars=copied_subs, enabled=validate)
                validate_seconds = int(time.time() - validate_start)
                if check is not None and check.ok:
                    print(f"[{ts()}] 1.2b Validacao OK")

            # 1.3 Limpar workdir (copia + .original criado pelo SMA + legendas externas)
            print(f"[{ts()}] 1.3 Limpando workdir...")
            _cleanup_work_files(work_dir, origin_file.name, copied_subs)

            if check is not None and not check.ok:
                _reject_output(result, check)
                emit_run_summary(result, copy_seconds=copy_seconds)
                emit_event(origin_file, result, None, tvdbid, movie=movie, status="failed",
                           error=f"Validação: {check.reason}", validation=check.to_event(),
                           timings={"download": copy_seconds, "convert": result.elapsed_seconds,
                                    "validate": validate_seconds})
                counts["fail"] += 1
                continue

            if options_only:
                emit_run_summary(result, copy_seconds=copy_seconds)
                counts["ok"] += 1
                continue

            if result.exit_code != 0 or not result.output_file or not result.output_file.exists():
                print(f"[{ts()}] ERRO: conversao falhou ou arquivo de saida nao encontrado")
                emit_run_summary(result, copy_seconds=copy_seconds)
                emit_event(origin_file, result, None, tvdbid, movie=movie, status="failed", error=f"Conversão (exit={result.exit_code})")
                counts["fail"] += 1
                continue

            # 1.4/1.5 Enviar para a origem em segundo plano (um envio por vez)
            finish_upload()
            print(f"[{ts()}] 1.4 Enviando para origem em segundo plano: {result.output_file.name}")
            upload = {
                "origin_file": origin_file,
                "result": result,
                "copy_seconds": copy_seconds,
                "episode_start": episode_start,
                "validation": check.to_event() if check is not None else None,
                "timings": {"download": copy_seconds, "convert": result.elapsed_seconds, "validate": validate_seconds},
            }
            upload["thread"] = threading.Thread(target=upload_worker, args=(upload,), daemon=True)
            upload["thread"].start()
    finally:
        finish_upload()
        # stopped for a priority item, or ended early: the ready pre-downloads stay for the resumed batch
        prefetcher.keep()

    return total, counts["ok"], counts["fail"], skipped


def _print_summary(total: int, ok: int, fail: int, log_dir: Path, skipped: int = 0) -> None:
    print("")
    print("======================== RESUMO ========================")
    print(f"Total:     {total}")
    print(f"OK:        {ok}")
    print(f"Pulados:   {skipped}")
    print(f"Falhas:    {fail}")
    print(f"Logs:      {log_dir}")
    print("========================================================")


def main() -> int:
    base_dir = Path(__file__).resolve().parent
    parser = build_parser(base_dir)
    args = parser.parse_args()

    # Load config.ini settings. Values passed explicitly on the CLI always win;
    # config.ini only fills in options that were omitted.
    cfg = load_runner_config(base_dir)

    if args.mode is None:
        args.mode = parse_mode(cfg.get("mode") or "full")
    if args.platform_target is None:
        args.platform_target = cfg.get("platform_target") or "auto"
    if args.recursive is None:
        args.recursive = bool(cfg.get("recursive", False))

    sma_root = Path(args.sma_root).expanduser().resolve()
    config_file, full_profile = resolve_profiles(args)
    if args.python:
        python_bin = Path(args.python).expanduser().resolve()
    else:
        python_bin = detect_sma_python(sma_root)
    log_dir = Path(args.log_dir).expanduser().resolve()

    if not (sma_root / "manual.py").is_file():
        print(f"Erro: manual.py nao encontrado: {sma_root / 'manual.py'}")
        return 1
    if not config_file.is_file():
        print(f"Erro: config nao encontrado: {config_file}")
        return 1
    # Checkup de padrão (#8): um perfil fora do padrão só seria descoberto na validação, depois
    # de baixar e converter tudo. Melhor parar agora, antes de gastar horas.
    if not args.skip_profile_check:
        divergences = check_profile(full_profile)
        if divergences:
            print(f"Erro: perfil fora do padrao: {full_profile.name} (sma-h264/padrao.ini)", flush=True)
            for div in divergences:
                print(f"  - {div.describe()}", flush=True)
            print("Corrija com: python sickbeard/profile_check.py --fix", flush=True)
            return 1
    version = ffmpeg_version_line(profile_ffmpeg(config_file))
    if is_broken_ffmpeg(version):
        print(f"Erro: {version.split(' Copyright')[0]}: o 9.0.x corta o áudio quando a legenda tem poucas falas. "
              f"Use 9.1+ ou 8.x.", flush=True)
        return 1
    if not python_bin.is_file():
        print(f"Erro: python nao encontrado: {python_bin}")
        return 1

    # Resolve work_dir: CLI > config.ini > default _work
    default_work = base_dir / "_work"
    work_dir_raw = args.work_dir
    if work_dir_raw == str(default_work) and cfg.get("work_dir"):
        work_dir = cfg["work_dir"].resolve()
    else:
        work_dir = Path(work_dir_raw).expanduser().resolve()

    # Resolve delete_original: CLI (--delete-original / --no-delete-original) > config.ini
    if args.delete_original is not None:
        delete_original = bool(args.delete_original)
    else:
        delete_original = bool(cfg.get("delete_original", False))

    # Resolve tvdbid: CLI > config.ini. In file-list (automatic) mode the
    # config.ini TVDB ID belongs to whatever series was last run manually, so
    # it must never be used as a fallback there.
    tvdbid: str | None = args.tvdbid or (None if args.file_list else cfg.get("tvdbid")) or None
    movie_arg: MovieMeta | None = None
    if args.media == "movie":
        movie_arg = MovieMeta(title=(args.movie_title or "").strip(), year=str(args.movie_year or "").strip(),
                              tmdbid=(args.tmdbid or None))
        tvdbid = None
    movie = movie_arg

    # Resolve skip_tag: CLI > config.ini > default
    skip_tag_cli = getattr(args, "skip_tag", None)
    if skip_tag_cli is not None:
        skip_tag = skip_tag_cli
    else:
        skip_tag = cfg.get("skip_tag", "")
    skip_tag = release_tag(skip_tag)  # 'Tag' or '-Tag' -> '-Tag'; '' = no tag

    # Resolve optional explicit file list (modo automatico)
    file_list: list[Path] | None = None
    rclone_sources: dict[str, str] = {}
    reconvert: set[str] = set()
    if getattr(args, "file_list", None):
        list_path = Path(args.file_list).expanduser().resolve()
        try:
            with list_path.open("r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, list):
                file_list, rclone_sources = parse_file_list(raw)
                reconvert = reconvert_paths(raw)
        except Exception as exc:
            print(f"Aviso: não foi possível ler file-list {list_path}: {exc}")
            file_list = None

    # Resolve origin_path: CLI > config.ini. When a file list is provided
    # the individual file paths drive processing, so skip config.ini origin_path.
    origin_path: Path | None = None
    if getattr(args, "origin_path", None):
        origin_path = Path(args.origin_path).expanduser().resolve()
    elif cfg.get("origin_path") and not file_list:
        origin_path = cfg["origin_path"].resolve()

    # ── CLOUD MODE ─────────────────────────────────────────────────
    if origin_path or file_list:
        if origin_path and not origin_path.exists():
            print(f"Erro: origin_path nao existe: {origin_path}")
            return 1
        if not work_dir or str(work_dir) == str(default_work):
            print("Erro: work_dir deve ser configurado em config.ini ou via --work-dir no modo cloud")
            return 1

        cloud_origin = origin_path
        if not cloud_origin and file_list:
            try:
                cloud_origin = Path(os.path.commonpath([str(p) for p in file_list]))
            except Exception:
                cloud_origin = file_list[0].parent

        prefetch = args.prefetch if args.prefetch is not None else int(cfg.get("prefetch", 2))
        movie = resolve_movie(movie_arg, file_list[0] if file_list else None)
        total, ok, fail, skipped = run_cloud_workflow(
            origin_path=cloud_origin,
            work_dir=work_dir,
            delete_original=delete_original,
            python_bin=python_bin,
            sma_root=sma_root,
            config_file=config_file,
            log_dir=log_dir,
            tvdbid=tvdbid,
            movie=movie,
            recursive=args.recursive,
            force_convert=args.force_convert,
            auto_mode=not args.no_auto,
            options_only=args.options_only,
            extra_args=args.extra,
            clean_console=not args.verbose_screen,
            skip_tag=skip_tag,
            file_list=file_list,
            prefetch=prefetch,
            rclone_sources=rclone_sources,
            reconvert=reconvert,
            mode=args.mode,
            validate=bool(cfg.get("validate_output", True)),
            stop_file=Path(args.stop_file) if args.stop_file else None,
        )
        _print_summary(total, ok, fail, log_dir, skipped=skipped)
        return 1 if fail > 0 else 0

    # ── NORMAL MODE ────────────────────────────────────────────────
    if not args.input:
        print("Erro: --input e obrigatorio quando origin_path nao esta configurado (config.ini ou --origin-path)")
        return 1

    input_path = Path(args.input).expanduser().resolve()
    if not input_path.exists():
        print(f"Erro: input nao existe: {input_path}")
        return 1

    if args.output_dir:
        output_dir = Path(args.output_dir).expanduser().resolve()
    else:
        if input_path.is_file():
            output_dir = (input_path.parent / "convertidos").resolve()
        else:
            output_dir = (input_path / "convertidos").resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    files = sorted(iter_videos(input_path, args.recursive))
    if not files:
        print(f"Nenhum arquivo de video suportado encontrado em: {input_path}")
        return 1

    total = 0
    ok = 0
    fail = 0
    print(f"Total de arquivos: {len(files)}")
    print(f"MM_JOB_TOTAL {json.dumps({'total': len(files)})}", flush=True)

    for file_path in files:
        total += 1
        movie = resolve_movie(movie_arg, file_path)
        if already_converted(file_path, output_dir, skip_tag, movie=movie):
            print(f"[{ts()}] PULANDO (ja convertido com tag '{skip_tag}'): {file_path.name}")
            print(f"MM_JOB_EVENT {json.dumps({'status': 'skipped'})}", flush=True)
            ok += 1
            continue
        emit_stage("convert", file_path)
        result = run_one(
            input_file=file_path,
            python_bin=python_bin,
            sma_root=sma_root,
            config_file=config_file,
            log_dir=log_dir,
            output_dir=output_dir,
            tvdbid=tvdbid,
            movie=movie,
            tag=skip_tag,
            work_dir=work_dir,
            in_place=args.in_place,
            keep_relative=args.keep_relative,
            allow_stage_copy=args.allow_stage_copy,
            auto_mode=not args.no_auto,
            force_convert=args.force_convert,
            no_delete=not args.allow_delete,
            options_only=args.options_only,
            extra_args=args.extra,
            clean_console=not args.verbose_screen,
        )

        emit_run_summary(result)

        check: ValidationResult | None = None
        timings = {"convert": result.elapsed_seconds}
        if result.exit_code == 0 and result.output_file and result.output_file.exists() and not args.options_only:
            emit_stage("validate", file_path)
            validate_start = time.time()
            check = validate_conversion(file_path, result, mode=args.mode, config_file=config_file,
                                        sidecars=find_related_files(file_path),
                                        enabled=bool(cfg.get("validate_output", True)))
            timings["validate"] = int(time.time() - validate_start)
        if check is not None and not check.ok:
            _reject_output(result, check)
            emit_series_event(file_path, result, None, tvdbid, movie=movie, status="failed",
                              error=f"Validação: {check.reason}", validation=check.to_event(),
                              timings=timings, mode=args.mode)
            fail += 1
        elif result.exit_code == 0:
            ok += 1
            if result.output_file and result.output_file.exists() and not args.options_only:
                emit_series_event(file_path, result, result.output_file, tvdbid, movie=movie,
                                  validation=check.to_event() if check is not None else None,
                                  timings=timings, mode=args.mode)
        else:
            emit_series_event(file_path, result, None, tvdbid, movie=movie, status="failed", error=f"Conversão (exit={result.exit_code})",
                              timings=timings, mode=args.mode)
            fail += 1

    _print_summary(total, ok, fail, log_dir)
    return 1 if fail > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
