"""Issue #15: the runner read SMA's output with the platform encoding (cp1252 on Windows) while SMA wrote
UTF-8. Bytes such as 0x81 ("Á") and 0x9D ("”") do not exist in cp1252, so one name killed the whole batch."""
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sickbeard"))

import run_sma_series as runner  # noqa: E402

ACCENTS = "Á Í ” ção"
OUTSIDE_CP1252 = "Łódź 日本"
_real_popen = subprocess.Popen


def windows_popen(*args, **kwargs):
    """Popen as on the Windows server: text mode without an explicit encoding decodes as cp1252."""
    if kwargs.get("text") and not kwargs.get("encoding"):
        kwargs["encoding"] = "cp1252"
    return _real_popen(*args, **kwargs)


class RunOneOutputEncodingTests(unittest.TestCase):
    """run_one with a fake manual.py, under the Windows default encoding on any system."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sma = self.root / "sma"
        self.sma.mkdir()
        self.video = self.root / "Show.S01E01.mkv"
        self.video.write_bytes(b"x")

    def _run(self, sma_code, io_encoding, console_encoding="utf-8"):
        """Runs the fake SMA; returns (exit code, runner log, what reached the console)."""
        (self.sma / "manual.py").write_text(f"import sys\n{sma_code}\n", encoding="utf-8")
        raw = io.BytesIO()
        console = io.TextIOWrapper(raw, encoding=console_encoding)
        with mock.patch.dict(os.environ, {"PYTHONIOENCODING": io_encoding}), \
                mock.patch.object(runner.subprocess, "Popen", windows_popen), \
                mock.patch.object(sys, "stdout", console):
            result = runner.run_one(
                input_file=self.video, python_bin=Path(sys.executable), sma_root=self.sma,
                config_file=self.root / "autoProcess.ini", log_dir=self.root / "logs",
                output_dir=self.root / "out", tvdbid=None, work_dir=self.root / "work", in_place=True,
                keep_relative=False, allow_stage_copy=False, auto_mode=True, force_convert=False,
                no_delete=True, options_only=False, extra_args=[], clean_console=False,
            )
            console.flush()
        return result.exit_code, result.log_file.read_text(encoding="utf-8"), raw.getvalue().decode(console_encoding)

    def test_accents_when_started_by_the_app(self):
        code, log, console = self._run(f"print({ACCENTS!r})", "utf-8")
        self.assertEqual(code, 0)
        self.assertIn(ACCENTS, log)
        self.assertIn(ACCENTS, console)

    def test_sma_writes_utf8_when_started_outside_the_app(self):
        code, log, _ = self._run(f"print({ACCENTS + OUTSIDE_CP1252!r})", "cp1252")
        self.assertEqual(code, 0)
        self.assertIn(ACCENTS + OUTSIDE_CP1252, log)

    def test_invalid_byte_does_not_stop_the_runner(self):
        code, log, _ = self._run(r"sys.stdout.buffer.write(b'antes \x81\xff depois\nfim\n')", "utf-8")
        self.assertEqual(code, 0)
        self.assertIn("antes \ufffd\ufffd depois", log)
        self.assertIn("fim", log)

    def test_console_that_cannot_show_a_character_does_not_stop_the_runner(self):
        code, log, console = self._run(f"print('Á ' + {OUTSIDE_CP1252!r})", "utf-8", console_encoding="cp1252")
        self.assertEqual(code, 0)
        self.assertIn("Á " + OUTSIDE_CP1252, log)
        self.assertIn("Á ?ód? ??", console)


if __name__ == "__main__":
    unittest.main()
