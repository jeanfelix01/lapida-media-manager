import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

import run_sma_series as runner  # noqa: E402


class StopFileTests(unittest.TestCase):
    """The automation asks an Acervo batch to stop: the current episode ends, the rest is not started."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin = root / "origem"
        self.origin.mkdir()
        self.work = root / "work"
        self.stop = root / "job.stop"
        self.files = []
        for n in (1, 2, 3):
            f = self.origin / f"Show.S01E0{n}.mkv"
            f.write_bytes(b"x" * 10)
            self.files.append(f)

    def tearDown(self):
        self.tmp.cleanup()

    def run_batch(self, on_convert):
        calls = []

        def fake_run_one(**kw):
            calls.append(kw["input_file"].name)
            on_convert(len(calls))
            return runner.RunResult(input_file=kw["input_file"], log_file=kw["log_dir"] / "x.log",
                                    elapsed_seconds=1, exit_code=1)

        with mock.patch.object(runner, "run_one", side_effect=fake_run_one), redirect_stdout(io.StringIO()) as out:
            result = runner.run_cloud_workflow(
                origin_path=None, work_dir=self.work, delete_original=False, python_bin=Path("python"),
                sma_root=self.work, config_file=self.work / "x.ini", log_dir=self.work / "logs", tvdbid=None,
                recursive=False, force_convert=False, auto_mode=True, options_only=False, extra_args=[],
                clean_console=True, file_list=list(self.files), prefetch=2, stop_file=self.stop)
        return calls, result, out.getvalue()

    def test_stops_after_current_episode_and_keeps_prefetch(self):
        calls, _, out = self.run_batch(lambda n: self.stop.touch() if n == 1 else None)
        self.assertEqual(calls, ["Show.S01E01.mkv"])
        self.assertIn("Lote interrompido", out)
        # the next episodes were already downloaded: they stay for the job that resumes the batch
        kept = sorted(p.name for p in self.work.glob("*.mkv"))
        self.assertEqual(kept, ["Show.S01E02.mkv", "Show.S01E03.mkv"])
        self.assertTrue(all(runner._kept_prefetch(self.work, f) for f in self.files[1:]))

    def test_resumed_batch_reuses_kept_prefetch(self):
        self.run_batch(lambda n: self.stop.touch() if n == 1 else None)
        self.stop.unlink()
        self.files = self.files[1:]
        copied = []
        real_copy = runner._copy_with_progress
        with mock.patch.object(runner, "_copy_with_progress",
                               side_effect=lambda src, dst, *a, **k: copied.append(src.name) or real_copy(src, dst, *a, **k)):
            calls, _, out = self.run_batch(lambda n: None)
        self.assertEqual(calls, ["Show.S01E02.mkv", "Show.S01E03.mkv"])
        self.assertEqual(copied, [])
        self.assertIn("ja baixado", out.lower())
        self.assertEqual(list(self.work.glob("*.mmprefetch")), [])

    def test_kept_prefetch_ignored_when_origin_size_changed(self):
        self.run_batch(lambda n: self.stop.touch() if n == 1 else None)
        self.files[1].write_bytes(b"y" * 20)  # upgrade with the same name
        self.assertFalse(runner._kept_prefetch(self.work, self.files[1]))
        self.assertTrue(runner._kept_prefetch(self.work, self.files[2]))

    def test_stale_kept_prefetch_removed(self):
        self.work.mkdir()
        old = self.work / "Old.S01E01.mkv"
        old.write_bytes(b"x")
        marker = self.work / ("Old.S01E01.mkv" + runner.PREFETCH_MARK_SUFFIX)
        marker.write_text("1")
        past = __import__("time").time() - 4 * 86400
        __import__("os").utime(marker, (past, past))
        runner._remove_stale_prefetch(self.work)
        self.assertFalse(old.exists())
        self.assertFalse(marker.exists())

    def _run_with_sibling(self, reconvert):
        (self.origin / "Show.S01E01.1080p.WEB-DL.AAC2.0.H.264-FeliX.mkv").write_bytes(b"old")
        self.files = self.files[:1]
        calls = []

        def fake_run_one(**kw):
            calls.append(kw["input_file"].name)
            return runner.RunResult(input_file=kw["input_file"], log_file=kw["log_dir"] / "x.log",
                                    elapsed_seconds=1, exit_code=1)

        with mock.patch.object(runner, "run_one", side_effect=fake_run_one), redirect_stdout(io.StringIO()):
            runner.run_cloud_workflow(
                origin_path=None, work_dir=self.work, delete_original=False, python_bin=Path("python"),
                sma_root=self.work, config_file=self.work / "x.ini", log_dir=self.work / "logs", tvdbid=None,
                recursive=False, force_convert=False, auto_mode=True, options_only=False, extra_args=[],
                clean_console=True, file_list=list(self.files), prefetch=0, skip_tag="-FeliX",
                reconvert={str(self.files[0])} if reconvert else None)
        return calls

    def test_converted_sibling_skips_normally(self):
        self.assertEqual(self._run_with_sibling(False), [])

    def test_reconvert_ignores_converted_sibling(self):
        # a broken -FeliX output stays visible on a stale mount listing (Clayface 2026-12-11)
        self.assertEqual(self._run_with_sibling(True), ["Show.S01E01.mkv"])

    def test_without_stop_file_runs_all(self):
        calls, _, _ = self.run_batch(lambda n: None)
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()


import threading  # noqa: E402
import time  # noqa: E402


class PrefetchStallTests(unittest.TestCase):
    """keep() (batch stopping) must not wait forever for a download that stopped moving."""

    def _prefetcher_with_stuck_download(self, tmp: Path, grow: bool):
        pf = runner._Prefetcher(tmp, depth=2)
        origin = tmp / "src" / "Show - S01E06.mkv"
        partial = tmp / (origin.name + runner.PARTIAL_SUFFIX)
        partial.write_bytes(b"x" * 10)
        release = threading.Event()

        def stuck():
            while not release.wait(0.05):
                if grow:
                    with open(partial, "ab") as fh:
                        fh.write(b"y")
            # a download that grew until released: done
        thread = threading.Thread(target=stuck, daemon=True)
        thread.start()
        pf._jobs[origin] = (thread, {"size": 100, "error": None, "seconds": None, "remote": None})
        self.addCleanup(release.set)
        return pf, origin, release

    def test_stalled_download_is_left_behind(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            pf, origin, _ = self._prefetcher_with_stuck_download(tmp, grow=False)
            start = time.time()
            pf.keep(stall_seconds=0.5)
            self.assertLess(time.time() - start, 5)
            self.assertEqual(pf._jobs, {})

    def test_moving_download_is_waited_for(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            pf, origin, release = self._prefetcher_with_stuck_download(tmp, grow=True)
            threading.Timer(1.5, release.set).start()
            start = time.time()
            pf.keep(stall_seconds=0.5)
            self.assertGreaterEqual(time.time() - start, 1.4)  # kept waiting while it grew
