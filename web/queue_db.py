"""AutoQueue with the same interface, stored in SQLite (table queue_items)."""
from __future__ import annotations

import json
import uuid
from datetime import datetime

from automation import STATUSES, merge_into_queue
from store import Store


def _row(item: dict) -> tuple:
    return (item["id"], item.get("status") or "pending", item.get("kind"), item.get("local_path"),
            item.get("available_at"), item.get("created_at"), item.get("updated_at"),
            json.dumps(item, ensure_ascii=False))


UPSERT = """INSERT INTO queue_items(id, status, kind, local_path, available_at, created_at, updated_at, data)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET status=excluded.status, kind=excluded.kind, local_path=excluded.local_path,
available_at=excluded.available_at, created_at=excluded.created_at, updated_at=excluded.updated_at,
data=excluded.data"""


class DbAutoQueue:
    def __init__(self, store: Store) -> None:
        self.store = store

    # JSON-era API kept for callers; the database is always current.
    def load(self) -> None:
        pass

    def save(self) -> None:
        pass

    def _items(self, conn=None, where: str = "", params=()) -> list[dict]:
        sql = f"SELECT data FROM queue_items {where} ORDER BY rowid"
        if conn is None:  # outside a write(): take the lock for the shared connection
            with self.store.read() as locked:
                rows = locked.execute(sql, params).fetchall()
        else:
            rows = conn.execute(sql, params).fetchall()
        return [json.loads(r["data"]) for r in rows]

    def add(self, items: list[dict]) -> int:
        added = 0
        with self.store.write() as conn:
            for item in items:
                existing = self._items(conn)
                accept, drop = merge_into_queue(existing, item)
                if not accept:
                    continue
                for item_id in drop:
                    conn.execute("DELETE FROM queue_items WHERE id = ?", (item_id,))
                full = dict(item)
                full.setdefault("id", uuid.uuid4().hex)
                full.setdefault("status", "pending")
                full.setdefault("attempts", 0)
                conn.execute(UPSERT, _row(full))
                added += 1
        return added

    def get(self, item_id: str) -> dict | None:
        found = self._items(where="WHERE id = ?", params=(item_id,))
        return found[0] if found else None

    def update(self, item_id: str, **fields) -> dict | None:
        with self.store.write() as conn:
            found = self._items(conn, "WHERE id = ?", (item_id,))
            if not found:
                return None
            item = found[0]
            item.update(fields)
            if "updated_at" not in fields:
                item["updated_at"] = datetime.now().timestamp()
            conn.execute(UPSERT, _row(item))
            return dict(item)

    def remove(self, item_id: str) -> bool:
        with self.store.write() as conn:
            return conn.execute("DELETE FROM queue_items WHERE id = ?", (item_id,)).rowcount > 0

    def by_status(self, *statuses: str) -> list[dict]:
        if not statuses:
            return self._items()
        marks = ",".join("?" for _ in statuses)
        return self._items(where=f"WHERE status IN ({marks})", params=statuses)

    def all(self) -> list[dict]:
        return self.by_status()

    def ready(self, now: float) -> list[dict]:
        ready = [i for i in self.by_status("pending") if float(i.get("available_at") or 0) <= now]
        ready.sort(key=lambda i: (float(i.get("created_at") or 0), float(i.get("available_at") or 0)))
        return ready

    def next_ready(self, now: float) -> dict | None:
        ready = self.ready(now)
        return ready[0] if ready else None

    def recover_after_restart(self) -> int:
        changed = 0
        with self.store.write() as conn:
            for item in self._items(conn, "WHERE status = ?", ("converting",)):
                # the batch continues before the rest of the queue (is_resuming)
                item.update(status="pending", job_id=None, last_job_id=item.get("job_id"), resume_after=[])
                conn.execute(UPSERT, _row(item))
                changed += 1
        return changed

    def counts(self) -> dict:
        out = {s: 0 for s in STATUSES}
        for row in self.store.query("SELECT status, COUNT(*) AS n FROM queue_items GROUP BY status"):
            out[row["status"]] = out.get(row["status"], 0) + row["n"]
        return out
