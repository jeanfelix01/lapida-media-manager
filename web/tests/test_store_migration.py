import json
import shutil
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from store import Store, migrate_json, open_store  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TODAY = date(2026, 12, 2)
NAMES = ("auto_queue.json", "jobs.json", "series.json")


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.web = Path(self.tmp.name)
        for name in NAMES:
            shutil.copy(FIXTURES / name, self.web / name)
        self.opened = []

    def tearDown(self):
        for s in self.opened:
            s.close()
        self.tmp.cleanup()

    def open(self):
        s = open_store(self.web, TODAY)
        self.opened.append(s)
        return s

    def expected(self):
        queue = json.loads((FIXTURES / "auto_queue.json").read_text(encoding="utf-8"))["items"]
        jobs = json.loads((FIXTURES / "jobs.json").read_text(encoding="utf-8"))
        series = json.loads((FIXTURES / "series.json").read_text(encoding="utf-8"))["series"]
        files = sum(len(v.get("episodes") or {}) + len(v.get("failures") or {}) for v in series.values())
        return {"queue": len(queue), "jobs": len(jobs), "files": files, "series": len(series)}

    def test_migrates_counts(self):
        s = self.open()
        n = lambda t: s.query(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"]  # noqa: E731
        exp = self.expected()
        self.assertEqual((n("queue_items"), n("jobs"), n("job_files"), n("series_meta")),
                         (exp["queue"], exp["jobs"], exp["files"], exp["series"]))

    def test_renames_after_commit(self):
        self.open()
        for name in NAMES:
            self.assertFalse((self.web / name).exists())
            self.assertTrue((self.web / f"{name}.migrado-20261202").exists())

    def test_queue_items_keep_fields(self):
        s = self.open()
        data = {r["id"]: json.loads(r["data"]) for r in s.query("SELECT id, data FROM queue_items")}
        self.assertEqual(data["e1"]["output"], "Y:\\N\\Andor\\x-FeliX.mkv")
        self.assertNotIn("kind", data["old"])
        self.assertEqual(data["c1"]["status"], "converting")

    def test_tolerates_odd_fields(self):
        (self.web / "jobs.json").write_text(json.dumps({"j1": {"cmd": [], "start_time": 5}}), encoding="utf-8")
        (self.web / "series.json").write_text(json.dumps({"series": {
            "x": {"name": "X", "failures": {"S01E01": {"error": "e"}}},
            "y": {"name": "Y", "episodes": {"bad-key": {"original_bytes": "12"}}},
        }}), encoding="utf-8")
        s = self.open()
        self.assertEqual(s.query("SELECT COUNT(*) AS n FROM job_files")[0]["n"], 2)

    def test_missing_files_ok(self):
        for name in NAMES:
            (self.web / name).unlink()
        s = self.open()
        self.assertEqual(s.query("SELECT COUNT(*) AS n FROM queue_items")[0]["n"], 0)

    def test_interrupted_migration_is_redone(self):
        """Process killed mid-migration (no cleanup ran): next start must migrate again, not open an empty DB."""
        with mock.patch("store.migrate_json", side_effect=SystemExit("morto")), \
                mock.patch("store._remove_db", lambda db: None):
            with self.assertRaises(SystemExit):
                open_store(self.web, TODAY)
        s = self.open()
        self.assertEqual(s.query("SELECT COUNT(*) AS n FROM queue_items")[0]["n"], self.expected()["queue"])

    def test_rename_failure_keeps_migrated_db(self):
        real = Path.replace

        def flaky(path, target):
            if Path(path).name == "jobs.json":
                raise PermissionError("em uso")
            return real(path, target)
        with mock.patch.object(Path, "replace", flaky):
            s = self.open()
        self.assertEqual(s.query("SELECT COUNT(*) AS n FROM queue_items")[0]["n"], self.expected()["queue"])
        self.assertTrue((self.web / "jobs.json").exists())
        self.assertTrue((self.web / "data" / "media-manager.db").exists())

    def test_odd_shapes_do_not_break(self):
        (self.web / "auto_queue.json").write_text("[]", encoding="utf-8")
        (self.web / "jobs.json").write_text('[{"a": 1}]', encoding="utf-8")
        (self.web / "series.json").write_text('["x"]', encoding="utf-8")
        s = self.open()
        self.assertEqual(s.query("SELECT COUNT(*) AS n FROM jobs")[0]["n"], 0)

    def test_failure_leaves_json_and_no_db(self):
        (self.web / "jobs.json").write_text("{", encoding="utf-8")
        with self.assertRaises(Exception):
            open_store(self.web, TODAY)
        for name in NAMES:
            self.assertTrue((self.web / name).exists(), name)
        self.assertFalse((self.web / "data" / "media-manager.db").exists())

    def test_existing_db_not_remigrated(self):
        self.open()
        shutil.copy(FIXTURES / "auto_queue.json", self.web / "auto_queue.json")
        with mock.patch("store.migrate_json") as mig:
            self.open()
        mig.assert_not_called()

    def test_corrupt_db_raises(self):
        db = self.web / "data" / "media-manager.db"
        db.parent.mkdir(parents=True)
        db.write_bytes(b"isto nao e sqlite" * 200)
        with self.assertRaises(RuntimeError):
            open_store(self.web, TODAY)

    def test_corrupt_db_connection_closed(self):
        """Windows keeps an open file locked: a failed open must close its connection."""
        import sqlite3
        import store as store_mod
        db = self.web / "data" / "media-manager.db"
        db.parent.mkdir(parents=True)
        db.write_bytes(b"isto nao e sqlite" * 200)
        opened = []
        real = sqlite3.connect

        def tracking(*a, **k):
            conn = real(*a, **k)
            opened.append(conn)
            return conn
        with mock.patch.object(store_mod.sqlite3, "connect", tracking):
            with self.assertRaises(RuntimeError):
                open_store(self.web, TODAY)
        self.assertTrue(opened)
        for conn in opened:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")

    def test_migrate_json_returns_counts(self):
        s = Store(self.web / "x.db")
        self.opened.append(s)
        self.assertEqual(migrate_json(s, self.web, TODAY), self.expected())


if __name__ == "__main__":
    unittest.main()
