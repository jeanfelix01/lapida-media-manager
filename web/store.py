"""SQLite storage: queue, jobs, per-file history, saved searches, internal state.

One shared connection (the app is one process with light traffic; per-thread connections
leaked one per Werkzeug request thread), WAL, every statement under one lock.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from datetime import date
from pathlib import Path

SCHEMA_VERSION = 1


def fold(text) -> str:
    """Accent- and case-insensitive form for searches ("Lá" and "LA" both become "la")."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()

SCHEMA = """
CREATE TABLE IF NOT EXISTS queue_items (
    id TEXT PRIMARY KEY, status TEXT NOT NULL, kind TEXT, local_path TEXT,
    available_at REAL, created_at REAL, updated_at REAL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_queue_status ON queue_items(status);
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY, start_time REAL, end_time REAL, running INTEGER, exit_code INTEGER,
    data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS job_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, kind TEXT, series_key TEXT, series TEXT,
    season INTEGER, episode INTEGER, title TEXT, year TEXT, tvdb_id TEXT, tmdb_id TEXT, status TEXT,
    error TEXT, mode TEXT, source TEXT, output TEXT, original_bytes INTEGER, encoded_bytes INTEGER,
    encoded_at REAL, timings TEXT, validation TEXT);
CREATE INDEX IF NOT EXISTS ix_files_episode ON job_files(series_key, season, episode);
CREATE INDEX IF NOT EXISTS ix_files_time ON job_files(encoded_at);
CREATE TABLE IF NOT EXISTS series_meta (
    series_key TEXT PRIMARY KEY, name TEXT, tvdb_id TEXT, total_episodes INTEGER);
CREATE TABLE IF NOT EXISTS acervo_searches (
    id TEXT PRIMARY KEY, name TEXT, created_at REAL, filters TEXT, results TEXT);
CREATE TABLE IF NOT EXISTS settings_kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER);
"""


class Store:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        with self._lock:
            try:
                conn = self.conn()
                conn.executescript(SCHEMA)
                if not conn.execute("SELECT version FROM schema_version").fetchone():
                    conn.execute("INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,))
            except BaseException:
                self.close()
                raise

    def conn(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
                try:
                    conn.row_factory = sqlite3.Row
                    conn.create_function("mm_fold", 1, fold, deterministic=True)
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA foreign_keys=ON")
                    conn.execute("PRAGMA busy_timeout=30000")
                except BaseException:
                    conn.close()  # Windows keeps an open file locked
                    raise
                self._conn = conn
            return self._conn

    @contextmanager
    def write(self):
        with self._lock:
            conn = self.conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    @contextmanager
    def read(self):
        """The shared connection, held under the lock (never use conn() without it)."""
        with self._lock:
            yield self.conn()

    def query(self, sql: str, params=()) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self.conn().execute(sql, params).fetchall()]

    def integrity_ok(self) -> bool:
        try:
            with self._lock:
                rows = self.conn().execute("PRAGMA integrity_check").fetchall()
        except sqlite3.DatabaseError:
            return False
        return len(rows) == 1 and rows[0][0] == "ok"

    def backup_daily(self, backup_dir: Path, today: date, keep: int = 7) -> Path | None:
        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        target = backup_dir / f"media-manager-{today:%Y%m%d}.db"
        if target.exists():
            return None
        partial = target.with_suffix(".db.tmp")
        dest = sqlite3.connect(partial)
        try:
            with self._lock:
                self.conn().backup(dest)
        finally:
            dest.close()
        partial.replace(target)
        for old in sorted(backup_dir.glob("media-manager-*.db"))[:-keep]:
            old.unlink(missing_ok=True)
        return target

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
            self._conn = None


# ── Migration from the JSON files ─────────────────────────────────

DB_NAME = "media-manager.db"
JSON_FILES = ("auto_queue.json", "jobs.json", "series.json")
_EP_KEY = re.compile(r"^S(\d+)E(\d+)", re.IGNORECASE)


def _read(web_dir: Path, name: str, default):
    path = Path(web_dir) / name
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding="utf-8"))  # invalid JSON aborts the migration


def _int(value) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def _season_episode(key: str) -> tuple[int, int]:
    m = _EP_KEY.match(str(key or ""))
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def migrate_json(store: Store, web_dir: Path, today: date) -> dict:
    """Import auto_queue.json, jobs.json and series.json in one transaction, then rename them."""
    queue = _read(web_dir, "auto_queue.json", {"items": []})
    jobs = _read(web_dir, "jobs.json", {})
    series = _read(web_dir, "series.json", {"series": {}})
    # Odd shapes (list instead of object) were read as empty by the old loaders: same here.
    raw_items = queue.get("items") if isinstance(queue, dict) else []
    items = [i for i in (raw_items if isinstance(raw_items, list) else []) if isinstance(i, dict) and i.get("id")]
    jobs = {k: v for k, v in jobs.items() if isinstance(v, dict)} if isinstance(jobs, dict) else {}
    raw_series = series.get("series") if isinstance(series, dict) else {}
    series = {k: v for k, v in raw_series.items() if isinstance(v, dict)} if isinstance(raw_series, dict) else {}
    files = 0
    with store.write() as conn:
        for item in items:
            conn.execute(
                "INSERT OR REPLACE INTO queue_items(id, status, kind, local_path, available_at, created_at, updated_at, data)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (item["id"], item.get("status") or "pending", item.get("kind"), item.get("local_path"),
                 item.get("available_at"), item.get("created_at"), item.get("updated_at"),
                 json.dumps(item, ensure_ascii=False)))
        for job_id, job in jobs.items():
            conn.execute(
                "INSERT OR REPLACE INTO jobs(job_id, start_time, end_time, running, exit_code, data) VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, job.get("start_time"), job.get("end_time"), 0, job.get("exit_code"),
                 json.dumps(dict(job, running=False), ensure_ascii=False)))
        for key, entry in series.items():
            name = str(entry.get("name") or key)
            tvdb = str(entry["tvdb_id"]) if entry.get("tvdb_id") else None
            rows = []
            for ep_key, ep in (entry.get("episodes") or {}).items():
                ep = ep if isinstance(ep, dict) else {}
                rows.append(("success", ep_key, None, ep.get("source"), ep.get("output"), _int(ep.get("original_bytes")),
                             _int(ep.get("encoded_bytes")), ep.get("encoded_at")))
            for ep_key, fail in (entry.get("failures") or {}).items():
                fail = fail if isinstance(fail, dict) else {}
                rows.append(("failed", ep_key, fail.get("error"), fail.get("source"), None, 0, 0, fail.get("failed_at")))
            for status, ep_key, error, source, output, orig, enc, when in rows:
                season, episode = _season_episode(ep_key)
                conn.execute(
                    "INSERT INTO job_files(job_id, kind, series_key, series, season, episode, tvdb_id, status, error,"
                    " source, output, original_bytes, encoded_bytes, encoded_at) VALUES (NULL, 'episode', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (key, name, season, episode, tvdb, status, error, source, output, orig, enc,
                     float(when) if isinstance(when, (int, float)) else float(_int(entry.get("last_encoded_at")))))
                files += 1
            conn.execute("INSERT OR REPLACE INTO series_meta(series_key, name, tvdb_id, total_episodes) VALUES (?, ?, ?, ?)",
                         (key, name, tvdb, _int(entry.get("total_episodes")) or None))
    return {"queue": len(items), "jobs": len(jobs), "files": files, "series": len(series)}


def _rename_migrated(web_dir: Path, today: date) -> None:
    """Mark the JSON files as migrated. They are never read again once the DB exists, so a
    failed rename (file held by antivirus/backup on Windows) is only logged."""
    for name in JSON_FILES:
        path = Path(web_dir) / name
        if path.is_file():
            try:
                path.replace(path.with_name(f"{name}.migrado-{today:%Y%m%d}"))
            except OSError as exc:
                print(f"[store] AVISO: não foi possível renomear {name}: {exc}", flush=True)


def _remove_db(db: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(f"{db}{suffix}").unlink(missing_ok=True)


def open_store(web_dir: Path, today: date) -> Store:
    """Open web_dir/data/media-manager.db, migrating the JSON files the first time."""
    db = Path(web_dir) / "data" / DB_NAME
    if not db.exists():
        # Build the DB under a temporary name; only a complete migration becomes the live DB,
        # so a crash midway leaves no empty DB behind and the next start migrates again.
        tmp = db.with_name(DB_NAME + ".tmp")
        _remove_db(tmp)
        building = Store(tmp)
        try:
            counts = migrate_json(building, web_dir, today)
            building.conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except BaseException:
            building.close()
            _remove_db(tmp)
            raise
        building.close()
        Path(tmp).replace(db)
        for suffix in ("-wal", "-shm"):
            Path(f"{tmp}{suffix}").unlink(missing_ok=True)
        _rename_migrated(web_dir, today)
        print(f"[store] Migração dos JSON concluída: {counts}", flush=True)
        store = Store(db)
        return store
    try:
        store = Store(db)
    except sqlite3.DatabaseError as exc:
        raise RuntimeError(f"banco {db} ilegível: {exc}") from exc
    if not store.integrity_ok():
        store.close()
        raise RuntimeError(f"banco {db} falhou no integrity_check")
    return store
