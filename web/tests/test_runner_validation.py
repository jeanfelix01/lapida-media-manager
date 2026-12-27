import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

import run_sma_series as runner  # noqa: E402
from validate_output import ValidationResult  # noqa: E402

_TMP = tempfile.mkdtemp()
SRC = Path(_TMP, "Show.S01E02.WEB-DL.mkv")
SRC.write_bytes(b"src")


def result(output=Path("out.mkv")):
    return runner.RunResult(input_file=SRC, log_file=Path("x.log"), elapsed_seconds=1, exit_code=0,
                            output_file=output, original_size_bytes=10, output_size_bytes=5)


class ValidateConversionTests(unittest.TestCase):
    def test_disabled_returns_none(self):
        with mock.patch.object(runner, "validate") as v:
            self.assertIsNone(runner.validate_conversion(SRC, result(), mode="full", config_file=Path("a.ini"),
                                                         sidecars=[], enabled=False))
            v.assert_not_called()

    def test_passes_through_result(self):
        ok = ValidationResult(True, None, {"size": True})
        with mock.patch.object(runner, "validate", return_value=ok) as v:
            r = runner.validate_conversion(SRC, result(), mode="audio", config_file=Path("a.ini"),
                                           sidecars=[Path("s.srt")], enabled=True)
        self.assertIs(r, ok)
        v.assert_called_once_with(SRC, Path("out.mkv"), mode="audio", profile_ini=Path("a.ini"),
                                  sidecars=[Path("s.srt")], video_copied=False)

    def test_tells_when_sma_copied_the_video(self):
        for options, copied in (({"video": {"codec": "copy"}}, True), ({"video": {"codec": "h264qsv"}}, False),
                                ({"video": None}, False), (None, False)):
            res = result()
            res.result_json = {"options": options}
            with mock.patch.object(runner, "validate") as v:
                runner.validate_conversion(SRC, res, mode="full", config_file=Path("a.ini"), sidecars=[], enabled=True)
            self.assertIs(v.call_args.kwargs["video_copied"], copied, options)

    def test_exception_becomes_failure(self):
        with mock.patch.object(runner, "validate", side_effect=OSError("x")):
            r = runner.validate_conversion(SRC, result(), mode="full", config_file=Path("a.ini"),
                                           sidecars=[], enabled=True)
        self.assertFalse(r.ok)
        self.assertIn("x", r.reason)


class SourceGoneTests(unittest.TestCase):
    def test_missing_source_skips_instead_of_rejecting(self):
        """SMA with --allow-delete removes the source; rejecting would then delete the only copy."""
        with tempfile.TemporaryDirectory() as d:
            out = Path(d, "out.mkv")
            out.write_bytes(b"x")
            with mock.patch.object(runner, "validate") as v:
                r = runner.validate_conversion(Path(d, "gone.mkv"), result(out), mode="full",
                                               config_file=Path("a.ini"), sidecars=[], enabled=True)
            self.assertIsNone(r)
            v.assert_not_called()


class ValidationSourceTests(unittest.TestCase):
    def test_prefers_work_copy(self):
        with tempfile.TemporaryDirectory() as d:
            work = Path(d, "Ep.mkv"); work.write_bytes(b"1")
            self.assertEqual(runner.validation_source(work, Path("/nope/Ep.mkv")), work)

    def test_uses_sma_original_rename(self):
        """SMA renames the in-place input to <name>.original."""
        with tempfile.TemporaryDirectory() as d:
            renamed = Path(d, "Ep.mkv.original"); renamed.write_bytes(b"1")
            self.assertEqual(runner.validation_source(Path(d, "Ep.mkv"), Path("/nope/Ep.mkv")), renamed)

    def test_falls_back_to_origin(self):
        with tempfile.TemporaryDirectory() as d:
            origin = Path(d, "orig.mkv"); origin.write_bytes(b"1")
            self.assertEqual(runner.validation_source(Path(d, "w", "Ep.mkv"), origin), origin)


class EventTests(unittest.TestCase):
    def test_event_includes_validation(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            runner.emit_series_event(SRC, result(), Path("out.mkv"), None, validation={"ok": True})
        self.assertIn('"validation": {"ok": true', buf.getvalue())

    def test_event_without_validation_has_no_key(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            runner.emit_series_event(SRC, result(), Path("out.mkv"), None)
        self.assertNotIn("validation", buf.getvalue())

    def test_event_includes_timings_and_mode(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            runner.emit_series_event(SRC, result(), Path("out.mkv"), None, timings={"convert": 5}, mode="audio")
        self.assertIn('"timings": {"convert": 5}', buf.getvalue())
        self.assertIn('"mode": "audio"', buf.getvalue())

    def test_event_without_timings_has_no_key(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            runner.emit_series_event(SRC, result(), Path("out.mkv"), None)
        self.assertNotIn("timings", buf.getvalue())

    def test_emit_stage_prints_marker(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            runner.emit_stage("convert", SRC)
        line = buf.getvalue().strip()
        self.assertTrue(line.startswith("MM_STAGE "), line)
        import json
        self.assertEqual(json.loads(line.removeprefix("MM_STAGE ")), {"stage": "convert", "source": str(SRC)})

    def test_emit_stage_rejects_unknown(self):
        with self.assertRaises(ValueError):
            runner.emit_stage("dancar", SRC)


class ConfigTests(unittest.TestCase):
    def test_config_default_true(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "config.ini").write_text("[Behavior]\nmode = full\n", encoding="utf-8")
            self.assertIs(runner.load_runner_config(Path(d))["validate_output"], True)

    def test_config_false(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "config.ini").write_text("[Behavior]\nvalidate_output = false\n", encoding="utf-8")
            self.assertIs(runner.load_runner_config(Path(d))["validate_output"], False)


if __name__ == "__main__":
    unittest.main()
