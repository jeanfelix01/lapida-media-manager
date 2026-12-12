"""Processing modes: which parts of a file (video, audio, legendas) get processed; the rest is copied.

`full` processes all three. Any other mode is built from the platform's full profile by turning
the parts it does not process into "copy" (`compose_profile`), so the full profile stays the only
place that says how each part is converted.
"""
from __future__ import annotations

import configparser
import functools
import shutil
import subprocess
import sys
from pathlib import Path

# Platform (Configurações / --platform-target) -> converter profile in sickbeard/sma-h264/config.
PLATFORM_PROFILES = {
    "qsv-fast": "autoProcess.qsv.fast.ini",
    "qsv": "autoProcess.qsv.ini",
    "qsv-quality": "autoProcess.qsv.quality.ini",
    "nvidia": "autoProcess.nvidia.ini",
    "rtx3070": "autoProcess.rtx3070.ini",
    "amd": "autoProcess.amd.ini",
    "bc250": "autoProcess.bc250.ini",
    "cpu": "autoProcess.cpu.ini",
    "macos": "autoProcess.macos.ini",
}
DEFAULT_PLATFORM = "qsv-fast"

# "auto": first encoder that really encodes a frame on this machine wins.
_AUTO_ORDER_MAC = (("h264_videotoolbox", "macos"),)
_AUTO_ORDER = (("h264_qsv", "qsv-fast"), ("h264_nvenc", "nvidia"))


def encoder_works(encoder: str, ffmpeg: str | None = None, timeout: int = 30) -> bool:
    """True when ffmpeg encodes one frame with `encoder` here. Listing it in `ffmpeg -encoders`
    is not enough: builds ship NVENC/QSV even on machines without that GPU."""
    exe = ffmpeg or shutil.which("ffmpeg")
    if not exe:
        return False
    cmd = [exe, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1",
           "-frames:v", "1", "-pix_fmt", "yuv420p", "-c:v", encoder, "-f", "null", "-"]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@functools.lru_cache(maxsize=None)
def detect_platform(ffmpeg: str | None = None) -> str:
    """Platform for "auto": Apple VideoToolbox (macOS), else Intel QSV, else NVIDIA NVENC, else CPU."""
    order = (_AUTO_ORDER_MAC if sys.platform == "darwin" else ()) + _AUTO_ORDER
    for encoder, platform in order:
        if encoder_works(encoder, ffmpeg):
            return platform
    return "cpu"


def resolve_platform(value: str | None) -> str:
    """Concrete platform: known values pass, "auto"/empty are detected, unknown -> default."""
    text = str(value or "").strip()
    if not text or text == "auto":
        return detect_platform()
    return text if text in PLATFORM_PROFILES else DEFAULT_PLATFORM

PARTS = ("video", "audio", "legendas")
ANIME_SUFFIX = "-anime"

# Settings that make SMA copy a part untouched (same values the old copy-only profiles used).
COPY_OVERRIDES = {
    "video": {"Video": {"codec": "copy"}},
    "audio": {"Audio": {
        "codec": "copy", "languages": "", "default-language": "", "include-original-language": "True",
        "filter": "", "force-filter": "False", "force-default": "False", "copy-original": "False",
    }},
    "legendas": {"Subtitle": {
        "codec": "copy", "languages": "", "default-language": "", "remove-bitstream-subs": "False",
        "force-default": "False", "include-original-language": "True", "filename-dispositions": "",
        "ignored-dispositions": "",
    }},
}


def parse_mode(text: str) -> str:
    """Canonical mode name ("legendas+video" -> "video+legendas"; all three parts -> "full")."""
    raw = (text or "").strip().lower()
    anime = raw.endswith(ANIME_SUFFIX)
    body = raw[: -len(ANIME_SUFFIX)] if anime else raw
    suffix = ANIME_SUFFIX if anime else ""
    if body == "full":
        return "full" + suffix
    parts = body.split("+")
    if not body or len(set(parts)) != len(parts) or any(p not in PARTS for p in parts):
        raise ValueError(f"modo inválido: {text!r}")
    if len(parts) == len(PARTS):
        return "full" + suffix
    return "+".join(p for p in PARTS if p in parts) + suffix


def mode_parts(mode: str) -> tuple[frozenset[str], bool]:
    canonical = parse_mode(mode)
    anime = canonical.endswith(ANIME_SUFFIX)
    body = canonical[: -len(ANIME_SUFFIX)] if anime else canonical
    parts = frozenset(PARTS) if body == "full" else frozenset(body.split("+"))
    return parts, anime


def compose_profile(full_ini: Path, mode: str, dest: Path) -> Path:
    """Write to `dest` the full profile with every part the mode does not process set to copy."""
    parts, _ = mode_parts(mode)
    if parts == frozenset(PARTS):
        raise ValueError("o modo full usa o perfil full direto")
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.read(full_ini, encoding="utf-8")
    for part in PARTS:
        if part in parts:
            continue
        for section, values in COPY_OVERRIDES[part].items():
            if not parser.has_section(section):
                parser.add_section(section)
            for key, value in values.items():
                parser.set(section, key, value)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "w", encoding="utf-8") as fh:
        parser.write(fh)
    return dest
