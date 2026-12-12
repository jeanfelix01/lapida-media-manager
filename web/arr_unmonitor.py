"""Unmonitor converted media in Sonarr/Radarr, so they stop hunting upgrades for it.

Only acts once the service already points at the new converted file (after the rescan);
otherwise returns "wait" so the caller retries later. Only DUAL files (Portuguese + original
audio, ".DUAL" in the name, plus the configured tag when there is one) are final: any other
file returns "not_dual" and stays monitored, so Sonarr/Radarr still grab the DUAL release.
`request(path, params=None, method="GET", body=None)` returns decoded JSON.
"""
from __future__ import annotations

import posixpath
import re
import unicodedata
from datetime import datetime, timezone
from typing import Callable

_DUAL_RE = re.compile(r"\bdual\b", re.IGNORECASE)


def _name(path: str) -> str:
    base = posixpath.basename(str(path or "").replace("\\", "/"))
    return unicodedata.normalize("NFC", base).casefold()


def _same(path: str, expected_name: str) -> bool:
    return bool(expected_name) and _name(path) == _name(expected_name)


def _final(path: str, tag: str = "") -> bool:
    """DUAL (and carrying our tag, when one is configured): nothing better left to download.

    Without a tag a DUAL file counts as final even if it was not converted here."""
    name = _name(path)
    mark = str(tag or "").strip().casefold()
    return (not mark or mark in name) and bool(_DUAL_RE.search(name))


def _aired(episode: dict) -> bool:
    raw = str(episode.get("airDateUtc") or "")
    if not raw:
        return False
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")) <= datetime.now(timezone.utc)
    except ValueError:
        return False


def unmonitor_episode(request: Callable, series_id: int, season: int, episode: int, expected_name: str,
                      tag: str = "") -> str:
    episodes = request("episode", {"seriesId": series_id}) or []
    ep = next((e for e in episodes
               if int(e.get("seasonNumber", -1)) == int(season) and int(e.get("episodeNumber", -1)) == int(episode)), None)
    if not ep or not ep.get("episodeFileId"):
        return "wait"
    ep_file = request(f"episodefile/{ep['episodeFileId']}") or {}
    if not _same(ep_file.get("path", ""), expected_name):
        return "wait"
    if not _final(ep_file.get("path", ""), tag):
        return "not_dual"
    request("episode/monitor", method="PUT", body={"episodeIds": [ep["id"]], "monitored": False})

    # The season flag only goes off when nothing in it is left to grab: every episode
    # aired, has a file, and that file is final (Sonarr also unmonitors its episodes).
    season_eps = [e for e in episodes if int(e.get("seasonNumber", -1)) == int(season)]
    complete = season_eps and all(e.get("episodeFileId") and _aired(e) for e in season_eps)
    all_optimized = False
    if complete:
        files = {f["id"]: f for f in (request("episodefile", {"seriesId": series_id}) or [])}
        all_optimized = all(_final(files.get(e["episodeFileId"], {}).get("path", ""), tag) for e in season_eps)
    if all_optimized:
        series = request(f"series/{series_id}") or {}
        seasons = series.get("seasons") or []
        target = next((s for s in seasons if int(s.get("seasonNumber", -1)) == int(season)), None)
        if target and target.get("monitored", True):
            target["monitored"] = False
            request(f"series/{series_id}", method="PUT", body=series)
    return "done"


def unmonitor_movie(request: Callable, movie_id: int, expected_name: str, tag: str = "") -> str:
    movie = request(f"movie/{movie_id}") or {}
    movie_file = movie.get("movieFile") or {}
    if not _same(movie_file.get("path") or movie_file.get("relativePath") or "", expected_name):
        return "wait"
    if not _final(movie_file.get("path") or movie_file.get("relativePath") or "", tag):
        return "not_dual"
    request("movie/editor", method="PUT", body={"movieIds": [int(movie_id)], "monitored": False})
    return "done"
