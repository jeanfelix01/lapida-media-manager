import sys
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from store import Store  # noqa: E402


def tables(store):
    return {r["name"] for r in store.query("SELECT name FROM sqlite_master WHERE type='table'")}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = Store(self.dir / "a.db")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_creates_schema_and_wal(self):
        self.assertLessEqual({"queue_items", "jobs", "job_files", "series_meta", "acervo_searches", "settings_kv",
                              "schema_version"}, tables(self.store))
        self.assertEqual(self.store.query("PRAGMA journal_mode")[0]["journal_mode"], "wal")

    def test_reopen_keeps_data(self):
        with self.store.write() as c:
            c.execute("INSERT INTO settings_kv(key, value) VALUES ('a', '1')")
        other = Store(self.dir / "a.db")
        self.assertEqual(other.query("SELECT value FROM settings_kv WHERE key='a'"), [{"value": "1"}])
        other.close()

    def test_write_rolls_back_on_error(self):
        with self.assertRaises(ValueError):
            with self.store.write() as c:
                c.execute("INSERT INTO settings_kv(key, value) VALUES ('b', '1')")
                raise ValueError("x")
        self.assertEqual(self.store.query("SELECT * FROM settings_kv"), [])

    def test_concurrent_writers_no_lock_error(self):
        errors = []

        def worker(n):
            try:
                for i in range(50):
                    with self.store.write() as c:
                        c.execute("INSERT INTO settings_kv(key, value) VALUES (?, ?)", (f"{n}-{i}", "v"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.store.query("SELECT COUNT(*) AS n FROM settings_kv")[0]["n"], 200)

    def test_threads_share_one_connection(self):
        """Werkzeug runs each request in a new thread: per-thread connections leaked forever."""
        seen = []
        threads = [threading.Thread(target=lambda: seen.append(id(self.store.conn()))) for _ in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(set(seen)), 1)

    def test_commit_failure_rolls_back_and_store_still_writes(self):
        with self.store.write() as c:
            c.execute("CREATE TABLE p(id INTEGER PRIMARY KEY)")
            c.execute("CREATE TABLE ch(pid INTEGER REFERENCES p(id) DEFERRABLE INITIALLY DEFERRED)")
        with self.assertRaises(Exception):
            with self.store.write() as c:
                c.execute("INSERT INTO ch(pid) VALUES (99)")  # fails only at COMMIT
        with self.store.write() as c:
            c.execute("INSERT INTO settings_kv(key, value) VALUES ('ok', '1')")
        self.assertEqual(self.store.query("SELECT value FROM settings_kv WHERE key='ok'"), [{"value": "1"}])

    def test_integrity_ok(self):
        self.assertTrue(self.store.integrity_ok())

    def test_backup_daily_once_and_keeps_7(self):
        with self.store.write() as c:
            c.execute("INSERT INTO settings_kv(key, value) VALUES ('k', 'v')")
        backups = self.dir / "backups"
        start = date(2026, 12, 1)
        for i in range(9):
            self.assertIsNotNone(self.store.backup_daily(backups, start + timedelta(days=i)))
        self.assertIsNone(self.store.backup_daily(backups, start + timedelta(days=8)))
        files = sorted(backups.glob("*.db"))
        self.assertEqual(len(files), 7)
        self.assertEqual(files[-1].name, "media-manager-20261209.db")
        copy = Store(files[-1])
        self.assertEqual(copy.query("SELECT value FROM settings_kv WHERE key='k'"), [{"value": "v"}])
        copy.close()


if __name__ == "__main__":
    unittest.main()
