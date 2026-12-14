"""Issue #10: h264_qsv fails at random ("device failed (-17)", "Invalid FrameType:0") on sources with
closed captions in the video. The runner runs SMA once more on the same file, and the SMA patch turns
off the encoder's closed-caption passthrough (a53cc) when the captions are stripped anyway."""
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sickbeard"))

import run_sma_series as runner  # noqa: E402

QSV_DEVICE = "[h264_qsv @ 0000014cea8b5fc0] Error during encoding: device failed (-17)"
QSV_FRAMETYPE = "[h264_qsv @ 000002904d810300] Invalid FrameType:0."
OTHER = "[sost#0:2/dvdsub @ 000001f464a455c0] Subtitle encoding currently only possible from text to text"


class TransientEncoderFailureTests(unittest.TestCase):
    def test_qsv_errors_are_transient(self):
        self.assertTrue(runner.is_transient_encoder_failure(["x", QSV_DEVICE]))
        self.assertTrue(runner.is_transient_encoder_failure([QSV_FRAMETYPE]))
        self.assertTrue(runner.is_transient_encoder_failure(["[hevc_qsv @ 01] Invalid FrameType:0."]))

    def test_other_errors_are_not(self):
        self.assertFalse(runner.is_transient_encoder_failure([OTHER, "Conversion failed!"]))
        self.assertFalse(runner.is_transient_encoder_failure(["device failed somewhere else"]))


class RunOneRetryTests(unittest.TestCase):
    """run_one with a fake manual.py that prints one error line and fails."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sma = self.root / "sma"
        self.sma.mkdir()
        self.calls = self.root / "calls.txt"
        self.video = self.root / "Show.S01E01.mkv"
        self.video.write_bytes(b"x")

    def tearDown(self):
        self.tmp.cleanup()

    def _fake_sma(self, line):
        (self.sma / "manual.py").write_text(textwrap.dedent(f"""
            import sys
            with open({str(self.calls)!r}, "a") as f:
                f.write("call\\n")
            print({line!r})
            print("There was an error processing file x, no output data received")
            sys.exit(1)
        """), encoding="utf-8")

    def _run(self):
        return runner.run_one(
            input_file=self.video, python_bin=Path(sys.executable), sma_root=self.sma,
            config_file=self.root / "autoProcess.ini", log_dir=self.root / "logs",
            output_dir=self.root / "out", tvdbid=None, work_dir=self.root / "work", in_place=True,
            keep_relative=False, allow_stage_copy=False, auto_mode=True, force_convert=False,
            no_delete=True, options_only=False, extra_args=[], clean_console=True,
        )

    def _calls(self):
        return len(self.calls.read_text().splitlines())

    def test_qsv_failure_runs_sma_again_once(self):
        self._fake_sma(QSV_DEVICE)
        result = self._run()
        self.assertEqual(self._calls(), 1 + runner.QSV_RETRIES)
        self.assertNotEqual(result.exit_code, 0)

    def test_other_failure_is_not_repeated(self):
        self._fake_sma(OTHER)
        self._run()
        self.assertEqual(self._calls(), 1)

    def test_no_retry_when_input_is_gone(self):
        self._fake_sma(QSV_FRAMETYPE)
        self.video.unlink()
        self._run()
        self.assertEqual(self._calls(), 1)


SMA_DIR = ROOT / "sickbeard" / "sickbeard_mp4_automator"


@unittest.skipUnless((SMA_DIR / "converter" / "avcodecs.py").is_file(), "SMA não instalado")
class QsvClosedCaptionPatchTests(unittest.TestCase):
    """sma-patches/01: -a53cc 0 on h264_qsv when the closed captions are stripped (remove_types=6)."""

    def _options(self, bsf):
        sys.path.insert(0, str(SMA_DIR))
        try:
            from converter.avcodecs import H264QSVCodec
        finally:
            sys.path.remove(str(SMA_DIR))
        opts = {"codec": "h264qsv", "map": 0, "crf": 26}
        if bsf:
            opts["bsf"] = bsf
        return H264QSVCodec().parse_options(opts)

    def test_a53cc_off_when_closed_captions_are_removed(self):
        for bsf in ("filter_units=remove_types=6", "filter_units=remove_types=6|39"):
            opts = self._options(bsf)
            self.assertIn("-a53cc", opts)
            self.assertEqual(opts[opts.index("-a53cc") + 1], "0")

    def test_a53cc_untouched_otherwise(self):
        self.assertNotIn("-a53cc", self._options(None))
        self.assertNotIn("-a53cc", self._options("filter_units=remove_types=39"))


if __name__ == "__main__":
    unittest.main()
