"""Checks a converted file against its source before the original is replaced.

Pure rules (`check_streams`) plus thin ffprobe/ffmpeg wrappers. Ideas from the
APP-CONVERTER validations, rewritten for SMA output.
"""
from __future__ import annotations

import configparser
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from modes import mode_parts

PT_LANGS = {"por", "pt", "pob", "ptb", "pt-br"}
DURATION_MIN_TOLERANCE = 5.0
DURATION_PCT_TOLERANCE = 0.005
SIZE_GROWTH_ALLOWED = 1.02  # audio/legendas: embedding an SRT may grow the file a little
DECODE_SECONDS = 20
# Same rules as SMA's config/custom.py (_PORTUGAL_RE / _BRAZIL_RE): those tracks are dropped.
PORTUGAL_RE = re.compile(r"portugal|european|europeu|\bpt[-_ ]?pt\b|\(pt\)", re.IGNORECASE)
BRAZIL_RE = re.compile(r"brazil|brasil|\bpt[-_ ]?br\b|\bpob\b", re.IGNORECASE)
COPIED_VIDEO_GROWTH_ALLOWED = 1.01  # video mode, but SMA copied the h264 track: nothing shrinks (issue #17)
NON_H264_GROWTH_ALLOWED = 1.5  # HEVC/AV1 -> H.264 is for compatibility and often grows
PT_SIDECAR_TAGS = (".pt.", ".pt-br.", ".por.", ".pob.")


@dataclass
class ValidationResult:
    ok: bool
    reason: str | None
    checks: dict[str, bool] = field(default_factory=dict)

    def to_event(self) -> dict:
        return {"ok": self.ok, "reason": self.reason, "checks": dict(self.checks)}


def processes_video(mode: str) -> bool:
    """True when the mode re-encodes the video (full, video and the video+... combinations)."""
    try:
        return "video" in mode_parts(mode)[0]
    except ValueError:
        return base_mode(mode) in ("full", "video")


def base_mode(mode: str) -> str:
    return (mode or "full").split("-", 1)[0] or "full"


def is_portuguese(stream: dict) -> bool:
    return str((stream.get("tags") or {}).get("language", "")).strip().casefold() in PT_LANGS


def _duration(info: dict) -> float | None:
    try:
        value = float((info.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value > 0:
        return value
    best = 0.0
    for stream in info.get("streams") or []:
        try:
            best = max(best, float(stream.get("duration") or 0))
        except (TypeError, ValueError):
            continue
    return best or None


def _lang_key(stream: dict) -> str:
    """Language used to pair an output track with its source track; Portuguese codes count as one."""
    return "por" if is_portuguese(stream) else str((stream.get("tags") or {}).get("language", "")).strip().casefold()


def _stream_duration(stream: dict) -> float | None:
    """A stream's own length: ffprobe's ``duration`` or, in MKV, the ``DURATION`` tag (HH:MM:SS.fff)."""
    try:
        value = float(stream.get("duration") or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value > 0:
        return value
    tags = stream.get("tags") or {}
    raw = str(tags.get("DURATION") or tags.get("duration") or "").strip()
    try:
        h, m, sec = raw.split(":")
        value = int(h) * 3600 + int(m) * 60 + float(sec)
    except ValueError:
        return None
    return value if value > 0 else None


def _clock(seconds: float) -> str:
    seconds = int(seconds)
    h, rest = divmod(seconds, 3600)
    return f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60}:{rest % 60:02d}"


def _of(info: dict, kind: str) -> list[dict]:
    return [s for s in info.get("streams") or [] if s.get("codec_type") == kind]


def check_streams(src: dict, out: dict, *, mode: str, src_size: int, out_size: int,
                  expect_pt_sub: bool, video_copied: bool = False) -> ValidationResult:
    video_mode = processes_video(mode)
    checks: dict[str, bool] = {}
    reasons: list[str] = []

    d_src, d_out = _duration(src), _duration(out)
    if not d_src or not d_out:
        checks["duration"] = False
        reasons.append("duração desconhecida")
    else:
        tolerance = max(DURATION_MIN_TOLERANCE, d_src * DURATION_PCT_TOLERANCE)
        checks["duration"] = abs(d_out - d_src) <= tolerance
        if not checks["duration"]:
            reasons.append(f"duração {d_out:.1f}s difere da origem {d_src:.1f}s")

    videos = _of(out, "video")
    if not videos:
        checks["video"] = False
        reasons.append("sem faixa de vídeo")
    elif video_mode and videos[0].get("codec_name") != "h264":
        checks["video"] = False
        reasons.append(f"vídeo em {videos[0].get('codec_name')}, esperado h264")
    else:
        checks["video"] = True

    audios = _of(out, "audio")
    foreign = sorted({_lang_key(s) for s in _of(src, "audio")} - {"por", "und", ""})
    if not audios:
        checks["audio"] = False
        reasons.append("sem faixa de áudio")
    elif any(is_portuguese(s) for s in _of(src, "audio")) and not any(is_portuguese(s) for s in audios):
        checks["audio"] = False
        reasons.append("áudio em português sumiu")
    elif foreign and all(is_portuguese(s) for s in audios):
        checks["audio"] = False
        reasons.append(f"só sobrou áudio em português; a origem também tem {', '.join(foreign)}")
    else:
        checks["audio"] = True

    # Each audio track must last as long as the movie (Clayface 2026-12-11: ffmpeg wrote both AAC tracks up to
    # 29:57 of a 1:48:54 file; the container duration comes from the video, so the check above passed).
    # A track is compared with the source track(s) of the same language when they carry a length: tracks of
    # one file may differ (Daryl Dixon 2026-12-16: eng ends with the video at 47:26, por runs to 47:44).
    src_by_lang: dict[str, list[float]] = {}
    for s in _of(src, "audio"):
        d = _stream_duration(s)
        if d:
            src_by_lang.setdefault(_lang_key(s), []).append(d)
    src_audio = [d for ds in src_by_lang.values() for d in ds]
    fallback = max(src_audio) if src_audio else d_src
    checks["audio_duration"] = True
    for stream in audios:
        same_lang = src_by_lang.get(_lang_key(stream))
        expected = max(same_lang) if same_lang else fallback
        if expected:
            tolerance = max(DURATION_MIN_TOLERANCE, expected * DURATION_PCT_TOLERANCE)
            d_audio = _stream_duration(stream)
            if d_audio and d_audio < expected - tolerance:
                checks["audio_duration"] = False
                lang = (stream.get("tags") or {}).get("language") or "?"
                reasons.append(f"áudio {lang} termina em {_clock(d_audio)}, a origem tem {_clock(expected)}")
                break

    checks["subtitle"] = (not expect_pt_sub) or any(is_portuguese(s) for s in _of(out, "subtitle"))
    if not checks["subtitle"]:
        reasons.append("legenda em português não foi embutida")

    src_video = next(iter(_of(src, "video")), {})
    if video_mode and src_video.get("codec_name", "h264") != "h264":
        checks["size"] = out_size <= src_size * NON_H264_GROWTH_ALLOWED
    elif video_mode and video_copied:
        checks["size"] = out_size <= src_size * COPIED_VIDEO_GROWTH_ALLOWED
    elif video_mode:
        checks["size"] = out_size < src_size
    else:
        checks["size"] = out_size <= src_size * SIZE_GROWTH_ALLOWED
    if not checks["size"]:
        reasons.append(f"tamanho {out_size} bytes não é menor que a origem ({src_size} bytes)")

    return ValidationResult(not reasons, reasons[0] if reasons else None, checks)


def _exe(name: str) -> str:
    return shutil.which(name) or name


def probe(path: Path, ffprobe: str = "ffprobe") -> dict:
    proc = subprocess.run(
        [_exe(ffprobe), "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe falhou em {path.name}: {proc.stderr.strip()[:300]}")
    return json.loads(proc.stdout or "{}")


# The check decodes into ffmpeg's null muxer. Some QSV outputs carry odd timestamps on the first
# few video packets (repeated/missing dts in the first ~0.3 s); the null muxer logs that as an error
# even though every frame decodes. A full decode of such a file (Wellwood, 2026-12-03) found no
# decoder error, so this muxer complaint alone does not fail the check.
_NOISE = ("non monotonically increasing dts to muxer",)


def _is_noise(line: str) -> bool:
    return line.startswith("[null @") and any(n in line for n in _NOISE)


def _real_errors(stderr: str) -> list[str]:
    """stderr lines minus the noise, including ffmpeg's "Last message repeated N times" summary
    of a noise line."""
    kept: list[str] = []
    after_noise = False
    for raw in stderr.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("Last message repeated"):
            if not after_noise:
                kept.append(line)
            continue
        after_noise = _is_noise(line)
        if not after_noise:
            kept.append(line)
    return kept


def decode_errors(path: Path, duration: float, ffmpeg: str = "ffmpeg", seconds: int = DECODE_SECONDS) -> list[str]:
    starts: list[float] = []
    for start in (0.0, max(0.0, duration / 2 - seconds / 2), max(0.0, duration - seconds - 5)):
        start = round(start, 2)
        if start not in starts:
            starts.append(start)
    errors: list[str] = []
    for start in starts:
        proc = subprocess.run(
            [_exe(ffmpeg), "-v", "error", "-nostdin", "-ss", str(start), "-t", str(seconds), "-i", str(path),
             "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
        )
        errors.extend(_real_errors(proc.stderr))
        if proc.returncode != 0:
            errors.append(f"exit={proc.returncode}")
        if len(errors) >= 10:
            break
    return errors[:10]


def _profile_embeds_subs(profile_ini: Path) -> bool:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(profile_ini, encoding="utf-8")
        return parser.getboolean("Subtitle", "embed-subs", fallback=True)
    except (configparser.Error, ValueError):
        return True


def expect_pt_subtitle(src_probe: dict, sidecars: list[Path], profile_ini: Path) -> bool:
    if not _profile_embeds_subs(profile_ini):
        return False
    for stream in _of(src_probe, "subtitle"):
        tags = stream.get("tags") or {}
        title = str(tags.get("title", ""))
        lang = str(tags.get("language", "")).strip().casefold()
        pt = is_portuguese(stream) or (lang == "und" and BRAZIL_RE.search(title))
        if pt and lang not in ("pt-pt", "pt_pt") and not PORTUGAL_RE.search(title):
            return True
    for sidecar in sidecars:
        name = Path(sidecar).name.casefold()
        if any(tag in name for tag in PT_SIDECAR_TAGS):
            return True
    return False


def validate(source: Path, output: Path, *, mode: str, profile_ini: Path, sidecars: list[Path],
             video_copied: bool = False) -> ValidationResult:
    src = probe(source)
    out = probe(output)
    result = check_streams(
        src, out, mode=mode,
        src_size=source.stat().st_size, out_size=output.stat().st_size,
        expect_pt_sub=expect_pt_subtitle(src, sidecars, profile_ini), video_copied=video_copied,
    )
    errors = decode_errors(output, _duration(out) or 0.0)
    result.checks["decode"] = not errors
    if errors:
        result.ok = False
        result.reason = result.reason or f"erro de decodificação: {errors[0]}"
    return result
