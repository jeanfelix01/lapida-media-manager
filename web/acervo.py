"""Acervo: pick titles worth optimizing from the Sonarr/Radarr catalog (API data only, no ffprobe)."""
from __future__ import annotations

import re
import unicodedata

from automation import is_optimized_release

GB = 10**9
CATALOGS = ("sonarr", "radarr")

_LANGS = {
    "portuguese": "por", "portuguese (brazil)": "por", "brazilian": "por", "brazilian portuguese": "por",
    "portugues": "por", "português": "por", "por": "por", "pt": "por", "pob": "por", "pt-br": "por", "ptbr": "por",
    "english": "eng", "eng": "eng", "en": "eng",
    "japanese": "jpn", "jpn": "jpn", "ja": "jpn",
    "spanish": "spa", "spa": "spa", "es": "spa",
}


def _bool(value, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "sim"}


def _float(value) -> float:
    try:
        return max(0.0, float(value or 0))
    except (TypeError, ValueError):
        return 0.0


def normalize_filters(data: dict) -> dict:
    catalog = str(data.get("catalog") or "sonarr").strip().lower()
    if catalog not in CATALOGS:
        raise ValueError(f"catálogo inválido: {catalog}")
    min_gb, max_gb = _float(data.get("min_gb")), _float(data.get("max_gb"))
    if max_gb and min_gb > max_gb:
        raise ValueError("GB mínimo maior que o máximo")
    return {
        "catalog": catalog,
        "root": str(data.get("root") or "").strip(),
        "min_gb": min_gb,
        "max_gb": max_gb,
        "hide_optimized": _bool(data.get("hide_optimized"), True),
        "custom_format": str(data.get("custom_format") or "").strip(),
        "subtitle_lang": str(data.get("subtitle_lang") or "").strip().lower(),
        "title": str(data.get("title") or "").strip(),
    }


def _norm(path: str) -> str:
    return str(path or "").replace("\\", "/")


def _under_root(path: str, root: str) -> bool:
    if not root:
        return True
    prefix = _norm(root).rstrip("/").casefold() + "/"
    return _norm(path).casefold().startswith(prefix)


def _fold(text) -> str:
    """Lowercase without accents ("Luisão" == "luisao")."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _title_ok(title: dict, filters: dict) -> bool:
    """Name search: title, original/sort title or any alternate title contains the text."""
    wanted = _fold(filters.get("title"))
    if not wanted:
        return True
    names = [title.get("title"), title.get("originalTitle"), title.get("sortTitle")]
    names += [a.get("title") for a in title.get("alternateTitles") or [] if isinstance(a, dict)]
    return any(wanted in _fold(n) for n in names if n)


def _in_range(size: int, filters: dict) -> bool:
    if filters.get("title"):  # looking for a specific title: show it whatever its size
        return True
    if size < filters["min_gb"] * GB:
        return False
    return not filters["max_gb"] or size <= filters["max_gb"] * GB


def languages(text) -> set[str]:
    out = set()
    for part in re.split(r"[/,;]", str(text or "")):
        key = part.strip().casefold()
        if key:
            out.add(_LANGS.get(key, key))
    return out


def _file_ok(file: dict, filters: dict, skip_groups: list[str]) -> bool:
    if filters["hide_optimized"] and is_optimized_release(file.get("path") or "", file.get("releaseGroup"),
                                                          skip_groups):
        return False
    cf = filters["custom_format"].casefold()
    if cf and cf not in {str(c.get("name") or "").casefold() for c in file.get("customFormats") or []}:
        return False
    lang = filters["subtitle_lang"]
    if lang and _LANGS.get(lang, lang) not in languages((file.get("mediaInfo") or {}).get("subtitles")):
        return False
    return True


def _entry(file: dict, season: int | None) -> dict:
    return {"file_id": file.get("id"), "season": season, "path": file.get("path") or "",
            "size": int(file.get("size") or 0), "release_group": file.get("releaseGroup")}


def _result(kind: str, title: dict, entries: list[dict], **ids) -> dict:
    size = sum(e["size"] for e in entries)
    seasons = sorted({e["season"] for e in entries if e["season"] is not None})
    return {"kind": kind, "id": title.get("id"), "title": title.get("title") or "", "year": title.get("year"),
            **ids, "path": title.get("path") or "", "size": size, "files": len(entries),
            "gb_per_file": round(size / GB / len(entries), 2), "seasons": seasons, "file_list": entries}


def _in_range_min(size: int, filters: dict) -> bool:
    return bool(filters.get("title")) or size >= filters["min_gb"] * GB


def prefilter_series(series: list[dict], filters: dict) -> list[dict]:
    """Series under the root whose whole size on disk could still fit the range (before per-file filters)."""
    out = []
    for s in series:
        if not _under_root(s.get("path") or "", filters["root"]) or not _title_ok(s, filters):
            continue
        size = int((s.get("statistics") or {}).get("sizeOnDisk") or 0)
        if size <= 0 or not _in_range_min(size, filters):
            continue
        out.append(s)
    return out


def series_results(series: list[dict], files_by_series: dict, filters: dict, skip_groups: list[str]) -> list[dict]:
    out = []
    for s in prefilter_series(series, filters):
        files = [x for x in files_by_series.get(s.get("id")) or [] if _file_ok(x, filters, skip_groups)]
        if not files:
            continue
        entries = sorted((_entry(x, int(x.get("seasonNumber") or 0)) for x in files),
                         key=lambda e: (e["season"], e["path"]))
        result = _result("series", s, entries, tvdb_id=s.get("tvdbId"))
        if _in_range(result["size"], filters):
            out.append(result)
    out.sort(key=lambda r: r["size"], reverse=True)
    return out


def movie_results(movies: list[dict], filters: dict, skip_groups: list[str]) -> list[dict]:
    out = []
    for m in movies:
        file = m.get("movieFile")
        if not m.get("hasFile") or not isinstance(file, dict) or not _under_root(m.get("path") or "", filters["root"]):
            continue
        if not _title_ok(m, filters):
            continue
        if not _file_ok(file, filters, skip_groups):
            continue
        result = _result("movie", m, [_entry(file, None)], tmdb_id=m.get("tmdbId"))
        if result["size"] > 0 and _in_range(result["size"], filters):
            out.append(result)
    out.sort(key=lambda r: r["size"], reverse=True)
    return out


_CHANNELS = {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}


def _resolution(width, height) -> str:
    """Standard label from the width first (1920x800 scope is still 1080p)."""
    w, h = int(width or 0), int(height or 0)
    if w >= 3800 or h >= 2100:
        return "4K"
    if w >= 1900 or h >= 1000:
        return "1080p"
    if w >= 1260 or h >= 700:
        return "720p"
    return f"{h}p" if h else ""


def _video_action(video: dict) -> str:
    """The analysis reason as what the conversion does. max-bitrate only decides that the video is
    re-encoded: the encoder works by quality (crf; QSV -global_quality), so the bitrate varies per
    scene and is not capped at that value."""
    reason = str(video.get("reason") or "")
    limit = re.search(r"limite (\d+)", reason)
    quality = f" em CRF {video['crf']}" if video.get("crf") else ""
    if reason.startswith("codec"):
        return f"converter para H.264{quality}"
    if reason.startswith("bitrate"):
        return f"reconverter{quality}" + (f" (passou de {limit.group(1)} kbps)" if limit else "")
    if reason.startswith("largura"):
        return f"reduzir resolução (limite {limit.group(1)} px)" if limit else "reduzir resolução"
    return "converter"


def analysis_summary(result: dict) -> dict:
    """What the Acervo shows per file: video and audio specs plus what the conversion does with
    each part, and for subtitles only the action (remove N tracks, embed external, nothing)."""
    def part(name):
        value = result.get(name)
        return value if isinstance(value, dict) else {}

    video, audio, sub = part("video"), part("audio"), part("subtitle")

    bits = [str(video.get("codec") or "").lower(), _resolution(video.get("width"), video.get("height"))]
    if video.get("bitrate"):
        bits.append(f"· {float(video['bitrate']) / 1000:.1f} Mbps")
    info = " ".join(b for b in bits if b)
    video_work = not video.get("ok")
    video_sum = {"info": info or "?", "work": video_work, "action": _video_action(video) if video_work else "copiar"}

    tracks = [f"{t.get('language') or '?'} {str(t.get('codec') or '?').upper()} "
              f"{_CHANNELS.get(int(t.get('channels') or 0), str(t.get('channels') or '?') + 'ch')}"
              for t in audio.get("streams") or []]
    if len(tracks) > 4:
        tracks = tracks[:3] + [f"+{len(tracks) - 3}"]
    audio_work = not audio.get("ok")
    audio_sum = {"info": " · ".join(tracks) or "sem áudio", "work": audio_work,
                 "action": "converter para AAC" if audio_work else "copiar"}

    removed, total = sub.get("removed"), len(sub.get("streams") or [])
    if sub.get("ok"):
        action = "nada a fazer"
    elif removed is None:  # analysis from before the counts existed
        action = sub.get("reason") or "processar"
    elif not sub.get("internal_pt") and sub.get("external"):
        action = "embutir legenda externa" + (f" · remover {removed} de {total}" if removed else "")
    elif not sub.get("internal_pt"):
        action = "sem legenda pt-BR" + (f" · remover {removed} de {total}" if removed else "")
    else:
        action = f"remover {removed} de {total} faixas"
    return {"video": video_sum, "audio": audio_sum, "legendas": {"action": action, "work": not sub.get("ok")}}
