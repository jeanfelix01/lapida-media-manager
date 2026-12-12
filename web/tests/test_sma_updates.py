"""SMA update from the panel: never alongside a conversion."""
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sma_updates import SmaUpdates  # noqa: E402


class FakeManager:
    def __init__(self):
        self.release = threading.Event()
        self.updated = threading.Event()

    def status(self, fetch=True):
        return {"behind": 2, "commits": [], "installed": {"short": "aaaaaaa"}, "error": None}

    def update(self, log=print):
        log("atualizando")
        self.release.wait(5)
        self.updated.set()
        return {"ok": True, "commit": "b" * 40, "changed": True}


class SmaUpdatesTests(unittest.TestCase):
    def make(self):
        upd = SmaUpdates(Path("nao-usado.py"))
        upd._manager = FakeManager()
        return upd

    def test_refuses_while_job_running(self):
        upd = self.make()
        self.assertIn("conversão", upd.start_update(lambda: False))
        self.assertFalse(upd.busy())

    def test_busy_until_done_then_rechecks(self):
        upd = self.make()
        self.assertIsNone(upd.start_update(lambda: True))
        self.assertTrue(upd.busy())
        self.assertIn("já", upd.start_update(lambda: True))
        upd._manager.release.set()
        self.assertTrue(upd._manager.updated.wait(5))
        for _ in range(100):
            if not upd.busy():
                break
            threading.Event().wait(0.05)
        snap = upd.snapshot()
        self.assertFalse(snap["updating"])
        self.assertTrue(snap["result"]["ok"])
        self.assertEqual(snap["status"]["behind"], 2)
        self.assertTrue(any("atualizando" in line for line in snap["log"]))


class AppBlocksJobsTests(unittest.TestCase):
    def test_start_job_refused_while_updating(self):
        try:
            from apptest import webapp
        except unittest.SkipTest:
            self.skipTest("flask indisponivel")
        with mock.patch.object(webapp.sma_updates, "busy", return_value=True), \
                mock.patch.object(webapp.threading, "Thread") as thread:
            self.assertIsNone(webapp._start_job(["python", "x.py"]))
            thread.assert_not_called()

    def test_update_route_409_with_running_job(self):
        try:
            from apptest import webapp
        except unittest.SkipTest:
            self.skipTest("flask indisponivel")
        with mock.patch.object(webapp, "_running_job_id", return_value="job1"), \
                mock.patch.object(webapp.sma_updates, "_run_update") as run:
            r = webapp.app.test_client().post("/api/sma/update", json={})
        self.assertEqual(r.status_code, 409)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
