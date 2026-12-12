import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from acervo_jobs import AnalysisRuns  # noqa: E402


def wait_done(runs, run_id, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        state = runs.get(run_id)
        if state["status"] != "running":
            return state
        time.sleep(0.01)
    raise AssertionError("análise não terminou")


class AnalysisRunsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.local = Path(self.tmp.name, "a.mkv")
        self.local.write_bytes(b"x")

    def tearDown(self):
        self.tmp.cleanup()

    def files(self, *paths):
        return [{"file_id": i, "local_path": str(p), "path": f"/m/{i}.mkv"} for i, p in enumerate(paths)]

    def test_local_then_remote_then_missing(self):
        runs = AnalysisRuns()
        remote_calls = []
        run_id = runs.start(
            self.files(self.local, "Y:/N/b.mkv", "Z:/fora/c.mkv"),
            analyze_local=lambda p: {"recommended_mode": "audio"},
            analyze_remote=lambda p, r: remote_calls.append((p, r)) or {"recommended_mode": "full-anime"},
            remote_for=lambda p: "netfelix:b.mkv" if p.startswith("Y:") else None,
        )
        state = wait_done(runs, run_id)
        self.assertEqual(state["status"], "done")
        self.assertEqual((state["total"], state["done"]), (3, 3))
        items = state["items"]
        self.assertEqual([(i["mode"], i["via"]) for i in items], [("audio", "local"), ("full-anime", "rclone"),
                                                                  (None, None)])
        self.assertEqual(remote_calls, [("Y:/N/b.mkv", "netfelix:b.mkv")])
        self.assertIn("não encontrado", items[2]["error"])
        self.assertEqual(items[0]["file_id"], 0)

    def test_item_carries_summary_of_the_file(self):
        runs = AnalysisRuns()
        analysis = {"recommended_mode": "video", "video": {"codec": "hevc", "width": 1920, "height": 1080,
                                                           "bitrate": 4000, "ok": False, "reason": "x"},
                    "audio": {"streams": [], "ok": True}, "subtitle": {"ok": True, "removed": 0, "streams": []}}
        run_id = runs.start(self.files(self.local), analyze_local=lambda p: analysis, analyze_remote=None,
                            remote_for=lambda p: None)
        item = wait_done(runs, run_id)["items"][0]
        self.assertEqual(item["summary"]["video"]["info"], "hevc 1080p · 4.0 Mbps")
        self.assertEqual(item["summary"]["legendas"]["action"], "nada a fazer")

    def test_skip_keeps_reason(self):
        runs = AnalysisRuns()
        run_id = runs.start(self.files(self.local), analyze_local=lambda p: {"recommended_mode": "skip",
                                                                              "skip_reason": "já no padrão"},
                            analyze_remote=None, remote_for=lambda p: None)
        item = wait_done(runs, run_id)["items"][0]
        self.assertEqual((item["mode"], item["reason"]), ("skip", "já no padrão"))

    def test_exception_becomes_item_error_and_run_continues(self):
        runs = AnalysisRuns()
        answers = iter([RuntimeError("ffprobe quebrou"), {"recommended_mode": "video"}])

        def analyze(p):
            a = next(answers)
            if isinstance(a, Exception):
                raise a
            return a
        run_id = runs.start(self.files(self.local, self.local), analyze_local=analyze, analyze_remote=None,
                            remote_for=lambda p: None)
        items = wait_done(runs, run_id)["items"]
        self.assertEqual(items[0]["mode"], None)
        self.assertIn("ffprobe quebrou", items[0]["error"])
        self.assertEqual(items[1]["mode"], "video")

    def test_cancel_stops_before_next_file(self):
        runs = AnalysisRuns()
        started, release = threading.Event(), threading.Event()

        def slow(p):
            started.set()
            release.wait(5)
            return {"recommended_mode": "full"}
        run_id = runs.start(self.files(self.local, self.local, self.local), analyze_local=slow, analyze_remote=None,
                            remote_for=lambda p: None)
        self.assertTrue(started.wait(5))
        self.assertTrue(runs.cancel(run_id))
        release.set()
        state = wait_done(runs, run_id)
        self.assertEqual(state["status"], "cancelled")
        self.assertEqual([i["mode"] for i in state["items"]], ["full", None, None])
        self.assertFalse(runs.cancel("nada"))

    def test_keeps_last_10_runs(self):
        runs = AnalysisRuns()
        ids = []
        for _ in range(12):
            run_id = runs.start([], analyze_local=lambda p: {}, analyze_remote=None, remote_for=lambda p: None)
            wait_done(runs, run_id)
            ids.append(run_id)
        self.assertIsNone(runs.get(ids[0]))
        self.assertIsNone(runs.get(ids[1]))
        self.assertIsNotNone(runs.get(ids[2]))

    def test_new_run_cancels_the_running_one(self):
        # Review #3: one analysis at a time; the superseded one stops before its next file.
        runs = AnalysisRuns()
        started, release = threading.Event(), threading.Event()

        def slow(p):
            started.set()
            release.wait(5)
            return {"recommended_mode": "full"}
        first = runs.start(self.files(self.local, self.local), analyze_local=slow, analyze_remote=None,
                           remote_for=lambda p: None)
        self.assertTrue(started.wait(5))
        second = runs.start(self.files(self.local), analyze_local=lambda p: {"recommended_mode": "audio"},
                            analyze_remote=None, remote_for=lambda p: None)
        release.set()
        self.assertEqual(wait_done(runs, first)["status"], "cancelled")
        self.assertEqual(wait_done(runs, second)["status"], "done")

    def test_running_run_is_never_evicted(self):
        runs = AnalysisRuns()
        release = threading.Event()
        first = runs.start(self.files(self.local), analyze_local=lambda p: (release.wait(5), {"recommended_mode": "full"})[1],
                           analyze_remote=None, remote_for=lambda p: None)
        # simulate 11 finished runs added later without going through start() (start would cancel `first`)
        with runs._lock:
            for n in range(11):
                runs._runs[f"old{n}"] = {"id": f"old{n}", "status": "done", "total": 0, "done": 0, "items": []}
            runs._evict()
        self.assertIsNotNone(runs.get(first))
        release.set()
        wait_done(runs, first)

    def test_non_dict_result_becomes_error(self):
        runs = AnalysisRuns()
        answers = iter([None, {"recommended_mode": "audio"}])
        run_id = runs.start(self.files(self.local, self.local), analyze_local=lambda p: next(answers),
                            analyze_remote=None, remote_for=lambda p: None)
        state = wait_done(runs, run_id)
        self.assertEqual(state["status"], "done")
        self.assertIn("análise falhou", state["items"][0]["error"])
        self.assertEqual(state["items"][1]["mode"], "audio")

    def test_get_returns_copy(self):
        runs = AnalysisRuns()
        run_id = runs.start(self.files(self.local), analyze_local=lambda p: {"recommended_mode": "audio"},
                            analyze_remote=None, remote_for=lambda p: None)
        state = wait_done(runs, run_id)
        state["items"][0]["mode"] = "x"
        self.assertEqual(runs.get(run_id)["items"][0]["mode"], "audio")


if __name__ == "__main__":
    unittest.main()
