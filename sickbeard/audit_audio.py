"""Lists library videos whose audio ends well before the video (issue #12). Read-only.

Usage: python sickbeard/audit_audio.py <pasta> [--tag=-FeliX] [--workers 4]
Reads only the file headers (ffprobe). Exit code 1 when a truncated track is found. A track a little shorter
than the video may come that way from the source (a dub without the end credits), hence the 30 s / 1 % slack.
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from validate_output import _clock, _duration, _of, _stream_duration, probe

VIDEO_SUFFIXES = {".mkv", ".mp4", ".m4v"}
MIN_SLACK = 30.0
PCT_SLACK = 0.01


def short_tracks(info: dict) -> tuple[list[tuple[str, float]], bool]:
    """([(language, seconds)] of the truncated audio tracks, True when something could not be determined)."""
    videos, audios = _of(info, "video"), _of(info, "audio")
    total = (_stream_duration(videos[0]) if videos else None) or _duration(info)
    if not total or not audios:
        return [], True
    slack = max(MIN_SLACK, total * PCT_SLACK)
    short, unknown = [], False
    for stream in audios:
        length = _stream_duration(stream)
        if length is None:
            unknown = True
        elif total - length > slack:
            short.append((str((stream.get("tags") or {}).get("language") or "und"), length))
    return short, unknown


def _check(path: Path) -> tuple[Path, list[tuple[str, float]], str | None]:
    try:
        short, unknown = short_tracks(probe(path))
    except Exception as exc:  # one unreadable file must not stop the audit
        return path, [], str(exc)
    return path, short, "sem áudio ou duração desconhecida" if unknown else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lista vídeos com áudio mais curto que o vídeo (só leitura).")
    parser.add_argument("root", type=Path)
    parser.add_argument("--tag", default="", help="só arquivos com este texto no nome (ex.: --tag=-FeliX)")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args(argv)
    if not args.root.is_dir():
        print(f"Erro: pasta não encontrada: {args.root}")
        return 2
    files = sorted(p for p in args.root.rglob("*") if p.suffix.lower() in VIDEO_SUFFIXES
                   and args.tag.casefold() in p.name.casefold() and p.is_file())
    bad = unsure = 0
    with ThreadPoolExecutor(max(1, args.workers)) as pool:
        for path, short, problem in pool.map(_check, files):
            name = path.relative_to(args.root)
            if short:
                bad += 1
                print(f"CURTO {name}: " + ", ".join(f"{lang} termina em {_clock(sec)}" for lang, sec in short),
                      flush=True)
            elif problem:
                unsure += 1
                print(f"? {name}: {problem}", flush=True)
    print(f"{len(files)} arquivos, {bad} com áudio curto, {unsure} sem conclusão")
    return 1 if bad else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
