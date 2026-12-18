import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

import run_sma_series as runner  # noqa: E402
from precheck import PrecheckResult  # noqa: E402


class PrecheckInWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin = root / "origem"
        self.origin.mkdir()
        self.work = root / "work"
        self.file = self.origin / "Show.S01E01.mkv"
        self.file.write_bytes(b"x" * 10)

    def tearDown(self):
        self.tmp.cleanup()

    def run_batch(self, precheck):
        calls = []

        def fake_run_one(**kw):
            calls.append(kw["input_file"].name)
            return runner.RunResult(input_file=kw["input_file"], log_file=kw["log_dir"] / "x.log",
                                    elapsed_seconds=1, exit_code=1)

        with mock.patch.object(runner, "run_one", side_effect=fake_run_one), \
                mock.patch.object(runner, "check_before_convert", side_effect=precheck), \
                redirect_stdout(io.StringIO()) as out:
            runner.run_cloud_workflow(
                origin_path=None, work_dir=self.work, delete_original=False, python_bin=Path("python"),
                sma_root=self.work, config_file=self.work / "x.ini", log_dir=self.work / "logs", tvdbid=None,
                recursive=False, force_convert=False, auto_mode=True, options_only=False, extra_args=[],
                clean_console=True, file_list=[self.file], prefetch=0)
        return calls, out.getvalue()

    def test_problem_fails_before_converting(self):
        calls, out = self.run_batch(lambda *a, **k: PrecheckResult("legenda externa x.srt termina em 46:19"))
        self.assertEqual(calls, [])
        self.assertIn("failed", out)
        self.assertIn("Pré-checagem: legenda externa x.srt termina em 46:19", out)
        self.assertEqual(list(self.work.glob("*.mkv")), [])

    def test_extracted_subtitles_are_cleaned_after_conversion(self):
        def precheck(work_file, *a, **k):
            vtt = work_file.parent / "Show.S01E01.por.2.vtt"
            vtt.write_text("WEBVTT\n", encoding="utf-8")
            return PrecheckResult(None, [vtt])

        calls, out = self.run_batch(precheck)
        self.assertEqual(calls, ["Show.S01E01.mkv"])
        self.assertIn("Legendas extraidas", out)
        self.assertEqual(list(self.work.glob("*.vtt")), [])

    def test_precheck_error_does_not_block(self):
        calls, out = self.run_batch(mock.Mock(side_effect=RuntimeError("ffprobe falhou")))
        self.assertEqual(calls, ["Show.S01E01.mkv"])
        self.assertIn("Aviso: pre-checagem", out)


if __name__ == "__main__":
    unittest.main()
