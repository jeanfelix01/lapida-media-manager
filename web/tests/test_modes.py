import configparser
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

from modes import compose_profile, mode_parts, parse_mode  # noqa: E402

FULL_INI = """[Converter]
ffmpeg = ffmpeg
[Video]
codec = h264qsv, h264, x264
max-bitrate = 2500
crf = 26
[Audio]
codec = aac
languages = por, eng
default-language = por
include-original-language = True
filter = aresample=async=1
force-filter = True
force-default = True
copy-original = False
[Subtitle]
# comentario
codec = srt
languages = por
default-language = por
remove-bitstream-subs = True
force-default = True
include-original-language = False
filename-dispositions = forced
ignored-dispositions =
[Universal Audio]
codec =
"""


class ParseModeTests(unittest.TestCase):
    def test_known_modes_are_kept(self):
        for m in ("full", "video", "audio", "legendas", "video+legendas", "audio+legendas",
                  "video+audio", "full-anime", "video+legendas-anime"):
            self.assertEqual(parse_mode(m), m)

    def test_order_is_canonical(self):
        self.assertEqual(parse_mode("legendas+video"), "video+legendas")
        self.assertEqual(parse_mode("audio+video"), "video+audio")
        self.assertEqual(parse_mode(" Legendas+Audio-anime "), "audio+legendas-anime")

    def test_all_three_parts_is_full(self):
        self.assertEqual(parse_mode("video+audio+legendas"), "full")
        self.assertEqual(parse_mode("legendas+audio+video-anime"), "full-anime")

    def test_invalid_modes_raise(self):
        for bad in ("", "x", "video+x", "video+video", "full+video", "-anime"):
            with self.assertRaises(ValueError, msg=bad):
                parse_mode(bad)

    def test_parts(self):
        self.assertEqual(mode_parts("full"), (frozenset({"video", "audio", "legendas"}), False))
        self.assertEqual(mode_parts("video+legendas-anime"), (frozenset({"video", "legendas"}), True))
        self.assertEqual(mode_parts("audio"), (frozenset({"audio"}), False))


class ComposeProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.full = self.tmp / "autoProcess.qsv.fast.ini"
        self.full.write_text(FULL_INI, encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _read(self, path):
        p = configparser.ConfigParser(interpolation=None)
        p.read(path, encoding="utf-8")
        return p

    def test_video_plus_subtitles_copies_audio(self):
        out = self._read(compose_profile(self.full, "video+legendas", self.tmp / "out.ini"))
        self.assertEqual(out["Video"]["codec"], "h264qsv, h264, x264")
        self.assertEqual(out["Video"]["crf"], "26")
        self.assertEqual(out["Audio"]["codec"], "copy")
        self.assertEqual(out["Audio"]["languages"], "")
        self.assertEqual(out["Audio"]["filter"], "")
        self.assertEqual(out["Audio"]["force-filter"], "False")
        self.assertEqual(out["Subtitle"]["codec"], "srt")
        self.assertEqual(out["Subtitle"]["languages"], "por")

    def test_video_only_copies_audio_and_subtitles(self):
        out = self._read(compose_profile(self.full, "video", self.tmp / "out.ini"))
        self.assertEqual(out["Video"]["codec"], "h264qsv, h264, x264")
        self.assertEqual(out["Audio"]["codec"], "copy")
        self.assertEqual(out["Subtitle"]["codec"], "copy")
        self.assertEqual(out["Subtitle"]["languages"], "")
        self.assertEqual(out["Subtitle"]["remove-bitstream-subs"], "False")
        self.assertEqual(out["Subtitle"]["include-original-language"], "True")

    def test_audio_plus_subtitles_copies_video(self):
        out = self._read(compose_profile(self.full, "audio+legendas-anime", self.tmp / "out.ini"))
        self.assertEqual(out["Video"]["codec"], "copy")
        self.assertEqual(out["Audio"]["codec"], "aac")
        self.assertEqual(out["Subtitle"]["languages"], "por")

    def test_source_profile_is_untouched(self):
        compose_profile(self.full, "legendas", self.tmp / "out.ini")
        self.assertEqual(self.full.read_text(encoding="utf-8"), FULL_INI)

    def test_full_mode_is_refused(self):
        with self.assertRaises(ValueError):
            compose_profile(self.full, "full", self.tmp / "out.ini")


if __name__ == "__main__":
    unittest.main()
