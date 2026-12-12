"""Automatic conversion queue for new Sonarr imports (pure logic, no network).

See docs/superpowers/specs/2026-12-01-auto-convert-sonarr-design.md.
"""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable

DEFAULT_SKIP_GROUPS: list[str] = []  # the configured tag is always added (app._auto_skip_groups)
STATUSES = ("pending", "converting", "converted", "done", "skipped", "failed")
WEBHOOK_EVENTS = {"Download", "Upgrade"}


def _norm_path(path: str | None) -> str:
    return str(path or "").replace("\\", "/").casefold()


def _stem(path: str) -> str:
    name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[0] if "." in name else name


def is_optimized_release(path: str, release_group: str | None, skip_groups: list[str]) -> bool:
    """True when the file already comes from an optimized group (our own tag or an ignored group)."""
    groups = [g.strip() for g in skip_groups if g and g.strip()]
    if not groups:
        return False
    if release_group and release_group.strip().casefold() in {g.casefold() for g in groups}:
        return True
    pattern = re.compile(r"-(" + "|".join(re.escape(g) for g in groups) + r")$", re.IGNORECASE)
    return bool(pattern.search(_stem(path)))


def new_item(
    *,
    series_id: int | None,
    tvdb_id: int | None,
    series_title: str,
    season: int,
    episode: int,
    episode_file_id: int | None,
    sonarr_path: str,
    local_path: str,
    release_group: str | None,
    now: float,
    settle_minutes: int,
) -> dict:
    return {
        "id": uuid.uuid4().hex,
        "series_id": series_id,
        "tvdb_id": tvdb_id,
        "series_title": series_title,
        "season": int(season or 0),
        "episode": int(episode or 0),
        "episode_file_id": episode_file_id,
        "sonarr_path": sonarr_path,
        "local_path": local_path,
        "release_group": release_group,
        "status": "pending",
        "source": "auto",  # "acervo" when sent from the Acervo (see item_category)
        "available_at": now + max(0, int(settle_minutes)) * 60,
        "created_at": now,
        "updated_at": now,
        "attempts": 0,
        "mode": None,
        "output": None,
        "error": None,
        "note": None,
        "job_id": None,
        "swap_after": None,
    }


def new_movie_item(
    *,
    movie_id: int | None,
    tmdb_id: int | None,
    imdb_id: str | None,
    title: str,
    year: int | str | None,
    movie_file_id: int | None,
    server_path: str,
    local_path: str,
    release_group: str | None,
    now: float,
    settle_minutes: int,
) -> dict:
    """Queue item for a Radarr movie. The server path lives in ``sonarr_path`` (shared field)."""
    item = new_item(series_id=None, tvdb_id=None, series_title="", season=0, episode=0, episode_file_id=None,
                    sonarr_path=server_path, local_path=local_path, release_group=release_group,
                    now=now, settle_minutes=settle_minutes)
    item.update(kind="movie", movie_id=movie_id, tmdb_id=tmdb_id, imdb_id=imdb_id, title=str(title or ""),
                year=int(year) if str(year or "").isdigit() else None, movie_file_id=movie_file_id)
    return item


def item_kind(item: dict) -> str:
    """'movie' or 'episode' (items saved before movies existed have no kind)."""
    return "movie" if item.get("kind") == "movie" else "episode"


def item_category(item: dict) -> str:
    """'acervo' (sent from the Acervo) or 'auto' (Sonarr/Radarr import; also old items without source).
    Automation items always go first: an Acervo item only starts when no automation item is pending."""
    return "acervo" if item.get("source") == "acervo" else "auto"


def is_prioritized(item: dict) -> bool:
    """The user pushed this item to the top of the queue (button "Prioridade")."""
    return bool(item.get("priority_at"))


def acervo_blocked(items: list[dict], auto_can_start: bool = True) -> bool:
    """True while an automation item is pending (ready or still settling/waiting for its file), so Acervo
    items must wait. Outside the window automation items cannot start, so they do not hold the Acervo
    (only Acervo items marked "ignore window" run then). A prioritized Acervo item is never held."""
    return auto_can_start and any(i.get("status") == "pending" and item_category(i) == "auto" for i in items)


ACTIVE_STATUSES = ("pending", "converting")


def active_ids(items: list[dict]) -> set:
    """Ids of the items still waiting or converting."""
    return {i.get("id") for i in items if i.get("status") in ACTIVE_STATUSES}


def is_resuming(item: dict, active: set) -> bool:
    """Episode of a batch that was stopped to let other items through (``resume_after`` = their ids) or
    that was running when the app restarted (empty list): once those items are done it continues before
    the rest of the queue."""
    waiting_for = item.get("resume_after")
    if waiting_for is None:
        return False
    return not any(i in active for i in waiting_for)


def jumps_queue(item: dict, active: set) -> bool:
    """Prioritized or resuming items are never held back for the automation queue."""
    return is_prioritized(item) or is_resuming(item, active)


def _priority_key(item: dict, active: set) -> tuple:
    """Prioritized items first (the last one pushed on top), then a stopped batch resuming, then
    automation before Acervo."""
    if is_prioritized(item):
        return (0, -float(item.get("priority_at") or 0))
    if is_resuming(item, active):
        return (1, 0.0)
    return (3, 0.0) if item_category(item) == "acervo" else (2, 0.0)


def by_priority(items: list[dict], everything: list[dict] | None = None) -> list[dict]:
    """Prioritized items (last pushed first), a stopped batch resuming, then automation items before Acervo
    items, keeping each group's order (stable sort). ``everything`` (default: items) tells which items are
    still active, for the resuming batches."""
    active = active_ids(everything if everything is not None else items)
    return sorted(items, key=lambda i: _priority_key(i, active))


def item_label(item: dict) -> str:
    if item_kind(item) == "movie":
        year = item.get("year")
        return f"{item.get('title') or '?'} ({year})" if year else str(item.get("title") or "?")
    return f"{item.get('series_title') or '?'} S{int(item.get('season') or 0):02d}E{int(item.get('episode') or 0):02d}"


def items_from_radarr_webhook(
    payload: dict,
    path_mapper: Callable[[str], str],
    now: float,
    settle_minutes: int,
) -> list[dict]:
    """Build queue items from a Radarr webhook payload (On Import / On Upgrade: eventType Download)."""
    if not isinstance(payload, dict) or payload.get("eventType") != "Download":
        return []
    movie_file = payload.get("movieFile") or {}
    server_path = str(movie_file.get("path") or "").strip()
    if not server_path:
        return []
    movie = payload.get("movie") or {}
    return [new_movie_item(
        movie_id=movie.get("id"),
        tmdb_id=movie.get("tmdbId"),
        imdb_id=movie.get("imdbId"),
        title=str(movie.get("title") or ""),
        year=movie.get("year"),
        movie_file_id=movie_file.get("id"),
        server_path=server_path,
        local_path=path_mapper(server_path),
        release_group=movie_file.get("releaseGroup"),
        now=now,
        settle_minutes=settle_minutes,
    )]


def items_from_webhook(
    payload: dict,
    path_mapper: Callable[[str], str],
    now: float,
    settle_minutes: int,
) -> list[dict]:
    """Build queue items from a Sonarr webhook payload (On Import / On Upgrade)."""
    if not isinstance(payload, dict) or payload.get("eventType") not in WEBHOOK_EVENTS:
        return []
    ep_file = payload.get("episodeFile") or {}
    sonarr_path = str(ep_file.get("path") or "").strip()
    if not sonarr_path:
        return []
    series = payload.get("series") or {}
    episodes = payload.get("episodes") or [{}]
    first = episodes[0] if episodes else {}
    # Multi-episode files are a single file: queue it once.
    return [new_item(
        series_id=series.get("id"),
        tvdb_id=series.get("tvdbId"),
        series_title=str(series.get("title") or ""),
        season=first.get("seasonNumber") or 0,
        episode=first.get("episodeNumber") or 0,
        episode_file_id=ep_file.get("id"),
        sonarr_path=sonarr_path,
        local_path=path_mapper(sonarr_path),
        release_group=ep_file.get("releaseGroup"),
        now=now,
        settle_minutes=settle_minutes,
    )]


def rclone_remote_path(local_path: str, local_root: str, remote: str) -> str | None:
    """Map a mount path (e.g. ``Y:\\NetFelix\\Series\\a.mkv``) to its rclone remote path.

    ``local_root`` is the mount folder that corresponds to ``remote`` (``netfelix:``
    or ``gd:base``). Returns None when not configured or the path is outside the root.
    """
    local_root = str(local_root or "").strip()
    remote = str(remote or "").strip()
    if not local_root or not remote:
        return None
    path = str(local_path or "").replace("\\", "/")
    root = local_root.replace("\\", "/").rstrip("/")
    if not path.casefold().startswith(root.casefold() + "/"):
        return None
    rest = path[len(root) + 1:].lstrip("/")
    if remote.endswith((":", "/")):
        return remote + rest
    return f"{remote}/{rest}"


def queue_positions(items: list[dict], now: float, batch_max: int = 12) -> dict[str, int]:
    """Order in which the worker will process the items (1 = next), for the panel's # column.

    The running batch comes first; then pending items in the worker's order (prioritized ones, last pushed
    first; a stopped batch resuming; then automation before Acervo; in each, ready ones by arrival, then those still settling), with each episode followed by the ready episodes of
    the same series, as the worker groups them in one job (up to batch_max). An estimate:
    the worker only batches episodes whose analysis picks the same mode."""
    def arrival(i: dict) -> tuple[float, float]:
        return float(i.get("created_at") or 0), float(i.get("available_at") or 0)

    order = sorted((i for i in items if i.get("status") == "converting"), key=arrival)
    pending = [i for i in items if i.get("status") == "pending"]
    while pending:
        # automation items (even those still settling) before any Acervo item: see acervo_blocked; a stopped
        # batch resumes once the items it waits for are placed (they run first)
        active = {i.get("id") for i in pending}
        pending.sort(key=lambda i: _priority_key(i, active) + (float(i.get("available_at") or 0) > now,)
                     + arrival(i))
        first = pending.pop(0)
        order.append(first)
        if item_kind(first) != "episode" or not first.get("series_id"):
            continue
        ready_first = float(first.get("available_at") or 0) <= now
        mates = [i for i in pending if item_kind(i) == "episode" and i.get("series_id") == first.get("series_id")
                 and item_category(i) == item_category(first)
                 and (float(i.get("available_at") or 0) <= now) == ready_first][:batch_max - 1]
        for mate in mates:
            pending.remove(mate)
            order.append(mate)
    return {i["id"]: n for n, i in enumerate(order, start=1)}


def in_window(now: datetime, start: str, end: str) -> bool:
    """True if now (HH:MM) is inside [start, end]; windows may cross midnight."""
    def minutes(value: str, default: int) -> int:
        try:
            hh, mm = str(value).strip().split(":")
            return int(hh) * 60 + int(mm)
        except (ValueError, AttributeError):
            return default

    s = minutes(start, 0)
    e = minutes(end, 23 * 60 + 59)
    cur = now.hour * 60 + now.minute
    if s <= e:
        return s <= cur <= e
    return cur >= s or cur <= e


def episode_is_playing(
    sessions: list[dict],
    series_title: str,
    season: int,
    episode: int,
    path: str | None,
) -> bool:
    target_path = _norm_path(path)
    title = (series_title or "").strip().casefold()
    for s in sessions:
        if target_path and _norm_path(s.get("file")) == target_path:
            return True
        if (
            title
            and str(s.get("grandparentTitle") or "").strip().casefold() == title
            and int(s.get("parentIndex") or -1) == int(season)
            and int(s.get("index") or -1) == int(episode)
        ):
            return True
    return False


def movie_is_playing(sessions: list[dict], title: str, year: int | None, path: str | None) -> bool:
    """A Plex session plays this movie: same file, or a movie session with the same title and year."""
    target_path = _norm_path(path)
    wanted = (title or "").strip().casefold()
    for s in sessions:
        if target_path and _norm_path(s.get("file")) == target_path:
            return True
        if (
            wanted
            and s.get("type") == "movie"
            and str(s.get("title") or "").strip().casefold() == wanted
            and str(s.get("year") or "") == str(year or "")
        ):
            return True
    return False


def _same_media(a: dict, b: dict) -> bool:
    """Same episode (series/season/episode) or same movie (movie_id); never across kinds."""
    if item_kind(a) != item_kind(b):
        return False
    if item_kind(a) == "movie":
        return a.get("movie_id") is not None and a.get("movie_id") == b.get("movie_id")
    return (a.get("series_id") == b.get("series_id") and a.get("season") == b.get("season")
            and a.get("episode") == b.get("episode"))


def merge_into_queue(existing: list[dict], incoming: dict) -> tuple[bool, list[str]]:
    """(accept?, ids to drop). A path already pending/converting/converted is not queued again;
    an upgrade replaces a still-pending item of the same media. An Acervo item is never an upgrade (its path
    may be stale): it is not queued while another item of the same media is pending."""
    path = _norm_path(incoming.get("local_path"))
    if any(_norm_path(i.get("local_path")) == path and i.get("status") in ("pending", "converting", "converted")
           for i in existing):
        return False, []
    same = [i["id"] for i in existing if i.get("status") == "pending" and _same_media(i, incoming)]
    if same and incoming.get("source") == "acervo":
        return False, []
    return True, same


class AutoQueue:
    """Persistent, thread-safe queue stored as JSON (atomic writes)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._items: list[dict] = []

    def load(self) -> None:
        with self._lock:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                items = data.get("items", []) if isinstance(data, dict) else []
                self._items = [i for i in items if isinstance(i, dict) and i.get("id")]
            except (OSError, ValueError):
                self._items = []

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps({"items": self._items}, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)

    def add(self, items: list[dict]) -> int:
        added = 0
        with self._lock:
            for item in items:
                accept, drop = merge_into_queue(self._items, item)
                if not accept:
                    continue
                self._items = [i for i in self._items if i["id"] not in drop]
                full = dict(item)
                full.setdefault("id", uuid.uuid4().hex)
                full.setdefault("status", "pending")
                full.setdefault("attempts", 0)
                self._items.append(full)
                added += 1
            if added:
                self.save()
        return added

    def get(self, item_id: str) -> dict | None:
        with self._lock:
            for i in self._items:
                if i["id"] == item_id:
                    return dict(i)
        return None

    def update(self, item_id: str, **fields) -> dict | None:
        with self._lock:
            for i in self._items:
                if i["id"] == item_id:
                    i.update(fields)
                    if "updated_at" not in fields:
                        i["updated_at"] = datetime.now().timestamp()
                    self.save()
                    return dict(i)
        return None

    def remove(self, item_id: str) -> bool:
        with self._lock:
            before = len(self._items)
            self._items = [i for i in self._items if i["id"] != item_id]
            if len(self._items) != before:
                self.save()
                return True
        return False

    def by_status(self, *statuses: str) -> list[dict]:
        with self._lock:
            return [dict(i) for i in self._items if not statuses or i.get("status") in statuses]

    def all(self) -> list[dict]:
        return self.by_status()

    def ready(self, now: float) -> list[dict]:
        """Pending items whose wait is over, oldest first."""
        with self._lock:
            ready = [dict(i) for i in self._items
                     if i.get("status") == "pending" and float(i.get("available_at") or 0) <= now]
        ready.sort(key=lambda i: (float(i.get("created_at") or 0), float(i.get("available_at") or 0)))
        return ready

    def next_ready(self, now: float) -> dict | None:
        ready = self.ready(now)
        return ready[0] if ready else None

    def recover_after_restart(self) -> int:
        """Items left 'converting' by a dead app go back to pending."""
        changed = 0
        with self._lock:
            for i in self._items:
                if i.get("status") == "converting":
                    i["status"] = "pending"
                    i["last_job_id"] = i.get("job_id")
                    i["job_id"] = None
                    i["resume_after"] = []  # the batch continues before the rest of the queue
                    changed += 1
            if changed:
                self.save()
        return changed

    def counts(self) -> dict:
        with self._lock:
            out = {s: 0 for s in STATUSES}
            for i in self._items:
                out[i.get("status", "pending")] = out.get(i.get("status", "pending"), 0) + 1
            return out
