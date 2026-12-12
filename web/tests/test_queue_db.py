import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from queue_db import DbAutoQueue  # noqa: E402
from store import Store  # noqa: E402
from test_automation import MovieItemTests, QueueTests, _item  # noqa: E402


class _DbFactory:
    def make_queue(self, path):
        store = Store(Path(path).with_suffix(".db"))
        self.__dict__.setdefault("_stores", []).append(store)
        return DbAutoQueue(store)

    def tearDown(self):
        # Windows cannot delete the temp dir while the .db is open: close first.
        for store in self.__dict__.get("_stores", []):
            store.close()
        super().tearDown()


class DbQueueTests(_DbFactory, QueueTests):
    def test_persisted_json(self):
        self.q.add([_item()])
        self.assertEqual(len(self.make_queue(self.path).all()), 1)


class DbMovieItemTests(_DbFactory, MovieItemTests):
    pass


class DbQueueExtraTests(_DbFactory, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.q = self.make_queue(Path(self.tmp.name) / "q.db")

    def tearDown(self):
        super().tearDown()  # closes the stores (Windows locks open files)
        self.tmp.cleanup()

    def test_upgrade_replaces_pending_no_duplicate(self):
        self.q.add([_item(path="Y:/a.mkv")])
        self.q.add([_item(path="Y:/b.mkv")])
        self.assertEqual([i["local_path"] for i in self.q.all()], ["Y:/b.mkv"])

    def test_recover_after_restart(self):
        self.q.add([_item()])
        iid = self.q.all()[0]["id"]
        self.q.update(iid, status="converting", job_id="j1")
        self.assertEqual(self.q.recover_after_restart(), 1)
        it = self.q.get(iid)
        self.assertEqual((it["status"], it["job_id"]), ("pending", None))

    def test_update_keeps_unknown_fields(self):
        self.q.add([_item()])
        iid = self.q.all()[0]["id"]
        self.q.update(iid, unmonitor="pending", unmonitor_after=5.0)
        it = self.q.get(iid)
        self.assertEqual((it["unmonitor"], it["unmonitor_after"]), ("pending", 5.0))
        self.assertTrue(it["updated_at"])

    def test_ready_order(self):
        self.q.add([_item(path="Y:/b.mkv", episode=2, available_at=0, created_at=2)])
        self.q.add([_item(path="Y:/a.mkv", episode=1, available_at=0, created_at=1)])
        self.assertEqual([i["local_path"] for i in self.q.ready(10)], ["Y:/a.mkv", "Y:/b.mkv"])

    def test_counts_and_missing(self):
        self.q.add([_item()])
        self.assertEqual(self.q.counts()["pending"], 1)
        self.assertIsNone(self.q.get("nope"))
        self.assertIsNone(self.q.update("nope", status="done"))
        self.assertFalse(self.q.remove("nope"))


# Imported only to subclass; keep discovery from running the JSON versions twice.
del QueueTests, MovieItemTests


class LockedReadsTests(unittest.TestCase):
    """The store has one shared connection: every use of it must hold the store lock
    (unlocked reads from request threads crashed the app with a segfault on macOS)."""

    def test_every_connection_use_holds_the_lock(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "q.db")
            try:
                q = DbAutoQueue(store)
                q.add([{"id": "a", "local_path": "x", "status": "pending", "series_id": 1, "season": 1, "episode": 1}])
                real = store.conn
                unlocked = []

                def checked():
                    if not store._lock._is_owned():
                        unlocked.append(True)
                    return real()
                store.conn = checked
                q.get("a"); q.all(); q.by_status("pending"); q.ready(10**12); q.next_ready(10**12); q.counts()
                q.update("a", note="x"); q.recover_after_restart()
                self.assertEqual(unlocked, [])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
