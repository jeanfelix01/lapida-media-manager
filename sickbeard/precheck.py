"""Checks run on the local copy before SMA converts it, so a doomed conversion fails in seconds.

- External subtitle ending after the video (FlashForward S01E02 2026-12-15: a .pt-br.srt timed for another
  cut made the output 110 s longer; the validation only caught it after the whole encode).
- Embedded subtitles ffmpeg cannot read (City of God S02E06 2026-12-15: 37 ``S_TEXT/WEBVTT`` tracks, a codec
  ID that ffmpeg 9.1 and master do not know; they were dropped). WebVTT tracks in the profile languages are
  extracted with MKVToolNix as ``.vtt`` side-cars, which SMA embeds like any external subtitle.
"""
from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from validate_output import (
    DURATION_MIN_TOLERANCE,
    DURATION_PCT_TOLERANCE,
    PORTUGAL_RE,
    PT_LANGS,
    _clock,
    _duration,
    probe,
)

TEXT_SIDECARS = {".srt", ".vtt", ".ass", ".ssa"}
_CUE_END = re.compile(r"-->\s*(?:(\d+):)?(\d{1,2}):(\d{2})[,.](\d{1,3})")
_ASS_END = re.compile(r"^Dialogue:[^,]*,[^,]*,(\d+):(\d{2}):(\d{2})[.](\d{1,3})", re.MULTILINE)
_MKVTOOLNIX_DIRS = (os.environ.get("MM_MKVTOOLNIX", ""), r"C:\Program Files\MKVToolNix")


# 9.0.x stops feeding the audio encoder when a subtitle track is sparse or ends early (Clayface, The Man with the
# Bag: audio cut at 34:48 of 1:53:34, exit code 0). Fixed in 9.1; 8.x is fine.
_BROKEN_FFMPEG = re.compile(r"^ffmpeg version n?9\.0(?!\d)")


def is_broken_ffmpeg(version_line: str) -> bool:
    return bool(_BROKEN_FFMPEG.match(version_line))


def ffmpeg_version_line(ffmpeg: str = "ffmpeg") -> str:
    """First line of ``ffmpeg -version``; '' when it cannot run (the conversion itself reports that)."""
    try:
        proc = subprocess.run([shutil.which(ffmpeg) or ffmpeg, "-version"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (proc.stdout or "").split("\n", 1)[0].strip()


def profile_ffmpeg(profile: Path) -> str:
    """The ffmpeg SMA will use: ``[Converter] ffmpeg`` of the profile."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(profile, encoding="utf-8-sig")
    except (OSError, configparser.Error, UnicodeDecodeError):
        return "ffmpeg"
    return parser.get("Converter", "ffmpeg", fallback="").strip() or "ffmpeg"


@dataclass
class PrecheckResult:
    problem: str | None = None
    extracted: list[Path] = field(default_factory=list)


def _seconds(h: str | None, m: str, s: str, frac: str) -> float:
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(frac.ljust(3, "0")) / 1000


def subtitle_end(text: str) -> float | None:
    """End of the last cue of an SRT/WebVTT/ASS text."""
    ends = [_seconds(*m.groups()) for m in _CUE_END.finditer(text)]
    ends += [_seconds(*m.groups()) for m in _ASS_END.finditer(text)]
    return max(ends) if ends else None


def late_sidecar(sidecars: list[Path], video_duration: float | None) -> str | None:
    if not video_duration:
        return None
    tolerance = max(DURATION_MIN_TOLERANCE, video_duration * DURATION_PCT_TOLERANCE)
    for sidecar in sidecars:
        if Path(sidecar).suffix.lower() not in TEXT_SIDECARS:
            continue
        try:
            end = subtitle_end(Path(sidecar).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if end and end > video_duration + tolerance:
            return (f"legenda externa {Path(sidecar).name} termina em {_clock(end)}, o vídeo tem "
                    f"{_clock(video_duration)} (sincronizada com outra versão?)")
    return None


def unreadable_subtitles(info: dict) -> list[dict]:
    return [s for s in info.get("streams") or []
            if s.get("codec_type") == "subtitle" and (s.get("codec_name") or "unknown") in ("unknown", "none")]


def _norm_lang(lang: str) -> str:
    lang = (lang or "").strip().casefold()
    return "por" if lang in PT_LANGS else lang


def _wanted(lang: str, languages: set[str]) -> bool:
    return not languages or _norm_lang(lang) in languages


def profile_subtitle_languages(profile_ini: Path) -> set[str]:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(profile_ini, encoding="utf-8")
        raw = parser.get("Subtitle", "languages", fallback="")
    except configparser.Error:
        raw = ""
    return {_norm_lang(x) for x in raw.split(",") if x.strip()}


def webvtt_extractions(mkvmerge_info: dict, stem: str, languages: set[str]) -> list[tuple[int, str]]:
    """(track id, side-car name) of the WebVTT tracks to extract. Names follow SMA's external subtitle rule:
    ``<video stem>.<language>.<id>[.default][.forced][.cc].vtt``; Portugal tracks are skipped like in SMA's custom.py."""
    out: list[tuple[int, str]] = []
    for t in mkvmerge_info.get("tracks") or []:
        props = t.get("properties") or {}
        if t.get("type") != "subtitles" or props.get("codec_id") != "S_TEXT/WEBVTT":
            continue
        lang = _norm_lang(props.get("language") or "und")
        if not _wanted(lang, languages):
            continue
        if lang == "por" and (str(props.get("language_ietf") or "").casefold() == "pt-pt"
                              or PORTUGAL_RE.search(str(props.get("track_name") or ""))):
            continue
        name = f"{stem}.{lang}.{t['id']}"
        if props.get("default_track"):
            name += ".default"
        if props.get("forced_track"):
            name += ".forced"
        if props.get("flag_hearing_impaired"):
            name += ".cc"
        out.append((t["id"], name + ".vtt"))
    return out


def mkvtoolnix() -> tuple[str, str] | None:
    """(mkvmerge, mkvextract) paths, or None when MKVToolNix is not installed."""
    for name in ("mkvmerge", "mkvextract"):
        if not shutil.which(name):
            break
    else:
        return "mkvmerge", "mkvextract"
    for folder in _MKVTOOLNIX_DIRS:
        if folder and (Path(folder) / "mkvextract.exe").exists() and (Path(folder) / "mkvmerge.exe").exists():
            return str(Path(folder) / "mkvmerge.exe"), str(Path(folder) / "mkvextract.exe")
    return None


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), **kw)


def check_before_convert(work_file: Path, sidecars: list[Path], profile_ini: Path, *,
                         probe_fn: Callable[[Path], dict] = probe, run: Callable = _run,
                         tools: tuple[str, str] | None | bool = True) -> PrecheckResult:
    info = probe_fn(work_file)
    problem = late_sidecar(sidecars, _duration(info))
    if problem:
        return PrecheckResult(problem)

    languages = profile_subtitle_languages(profile_ini)
    bad = [s for s in unreadable_subtitles(info) if _wanted((s.get("tags") or {}).get("language", "und"), languages)]
    if not bad:
        return PrecheckResult()
    if tools is True:
        tools = mkvtoolnix()
    if not tools or work_file.suffix.lower() != ".mkv":
        return PrecheckResult(f"{len(bad)} legenda(s) interna(s) em formato que o ffmpeg não lê; "
                              "instale o MKVToolNix para extraí-las")
    mkvmerge, mkvextract = tools
    proc = run([mkvmerge, "-J", str(work_file)])
    try:
        targets = webvtt_extractions(json.loads(proc.stdout or "{}"), work_file.stem, languages)
    except ValueError:
        targets = []
    if not targets:
        return PrecheckResult(f"{len(bad)} legenda(s) interna(s) em formato que o ffmpeg não lê "
                              "(não são WebVTT; o MKVToolNix não extraiu)")
    outs = [work_file.parent / name for _, name in targets]
    proc = run([mkvextract, str(work_file), "tracks", *[f"{tid}:{out}" for (tid, _), out in zip(targets, outs)]])
    extracted = [p for p in outs if p.exists()]
    if proc.returncode not in (0, 1) or len(extracted) != len(outs):  # mkvextract: 1 = warnings
        return PrecheckResult(f"mkvextract falhou ao extrair as legendas WebVTT (exit {proc.returncode})", extracted)
    return PrecheckResult(None, extracted)
