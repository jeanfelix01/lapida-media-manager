"""Manual tab: /api/run for series and movies."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from apptest import webapp  # noqa: E402


class ManualRunTests(unittest.TestCase):
    def setUp(self):
        self.client = webapp.app.test_client()
        self.started = []
        patches = [
            mock.patch.object(webapp, "_start_job", side_effect=lambda cmd, **kw: self.started.append(cmd) or "job1"),
            mock.patch.object(webapp, "write_config", lambda data: None),
            mock.patch.object(webapp, "_running_job_id", lambda: None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_movie_skips_tvdb_and_runs_as_movie(self):
        with mock.patch.object(webapp, "_search_tvdb", side_effect=AssertionError("TVDB não é para filmes")):
            resp = self.client.post("/api/run", json={
                "origin_path": r"\\nas\Filmes\D\Dogville (2003)", "media": "movie", "mode": "full",
                "platform_target": "cpu", "delete_original": True, "work_dir": "/tmp/work"})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        cmd = self.started[0]
        self.assertIn("--media=movie", cmd)
        self.assertIn("--platform-target=cpu", cmd)
        self.assertIn("--delete-original", cmd)
        self.assertFalse([c for c in cmd if c.startswith("--tvdbid")])

    def test_series_still_needs_a_confirmed_tvdb_id(self):
        with mock.patch.object(webapp, "_search_tvdb", return_value=[]):
            resp = self.client.post("/api/run", json={"origin_path": r"\\nas\Series\O\Oz (1997)", "mode": "full"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.started, [])


if __name__ == "__main__":
    unittest.main()
