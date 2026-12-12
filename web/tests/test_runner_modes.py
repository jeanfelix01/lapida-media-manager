import configparser
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

import run_sma_series as runner  # noqa: E402

PROFILE = """[Video]
codec = {video}
[Audio]
codec = aac
languages = por, eng
[Subtitle]
codec = srt
languages = {subs}
"""


class ResolveModeConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = self.tmp / "config"
        self.cfg.mkdir()
        (self.cfg / "autoProcess.ini").write_text(PROFILE.format(video="h264", subs="por"), encoding="utf-8")
        (self.cfg / "autoProcess.qsv.fast.ini").write_text(PROFILE.format(video="h264qsv, h264", subs="por"),
                                                         encoding="utf-8")
        (self.cfg / "autoProcess.anime.ini").write_text(PROFILE.format(video="h264qsv", subs="por, eng, jpn"),
                                                       encoding="utf-8")
        self.out = self.tmp / "composed"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def args(self, *extra):
        parser = runner.build_parser(self.tmp)
        return parser.parse_args(["--config", str(self.cfg / "autoProcess.ini"),
                                  "--platform-target", "qsv-fast", *extra])

    def read(self, path):
        p = configparser.ConfigParser(interpolation=None)
        p.read(path, encoding="utf-8")
        return p

    def test_mode_argument_is_canonical(self):
        self.assertEqual(self.args("--mode", "legendas+video").mode, "video+legendas")

    def test_full_uses_platform_profile(self):
        path = runner.resolve_mode_config(self.args("--mode", "full"), composed_dir=self.out)
        self.assertEqual(path, (self.cfg / "autoProcess.qsv.fast.ini").resolve())

    def test_combined_mode_is_composed_from_platform_full(self):
        path = runner.resolve_mode_config(self.args("--mode", "video+legendas"), composed_dir=self.out)
        self.assertEqual(path.parent, self.out.resolve())
        p = self.read(path)
        self.assertEqual(p["Video"]["codec"], "h264qsv, h264")
        self.assertEqual(p["Audio"]["codec"], "copy")
        self.assertEqual(p["Subtitle"]["codec"], "srt")

    def test_single_mode_is_composed_too(self):
        p = self.read(runner.resolve_mode_config(self.args("--mode", "video"), composed_dir=self.out))
        self.assertEqual(p["Video"]["codec"], "h264qsv, h264")
        self.assertEqual(p["Subtitle"]["codec"], "copy")

    def test_anime_mode_is_composed_from_anime_profile(self):
        p = self.read(runner.resolve_mode_config(self.args("--mode", "audio+legendas-anime"),
                                                 composed_dir=self.out))
        self.assertEqual(p["Video"]["codec"], "copy")
        self.assertEqual(p["Subtitle"]["languages"], "por, eng, jpn")

    def test_full_anime_uses_anime_profile(self):
        path = runner.resolve_mode_config(self.args("--mode", "full-anime"), composed_dir=self.out)
        self.assertEqual(path, (self.cfg / "autoProcess.anime.ini").resolve())

    def test_explicit_single_mode_profile_still_wins(self):
        own = self.tmp / "meu-video.ini"
        own.write_text(PROFILE.format(video="x264", subs=""), encoding="utf-8")
        path = runner.resolve_mode_config(self.args("--mode", "video", "--config-video", str(own)),
                                          composed_dir=self.out)
        self.assertEqual(path, own.resolve())


if __name__ == "__main__":
    unittest.main()
