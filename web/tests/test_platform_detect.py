"""Platform "auto": detected by encoding a test frame, never guessed from a profile."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import modes  # noqa: E402


def fake_works(*available):
    return lambda encoder, ffmpeg=None, timeout=30: encoder in available


class DetectTests(unittest.TestCase):
    def setUp(self):
        modes.detect_platform.cache_clear()

    def tearDown(self):
        modes.detect_platform.cache_clear()

    def detect(self, platform, *available):
        with mock.patch.object(modes.sys, "platform", platform), \
                mock.patch.object(modes, "encoder_works", side_effect=fake_works(*available)):
            modes.detect_platform.cache_clear()
            return modes.detect_platform()

    def test_order(self):
        self.assertEqual(self.detect("win32", "h264_qsv", "h264_nvenc"), "qsv-fast")
        self.assertEqual(self.detect("win32", "h264_nvenc"), "nvidia")  # Windows + RTX: was "cpu"
        self.assertEqual(self.detect("linux"), "cpu")
        self.assertEqual(self.detect("darwin", "h264_videotoolbox"), "macos")
        self.assertEqual(self.detect("linux", "h264_videotoolbox"), "cpu")  # VideoToolbox only on macOS

    def test_resolve(self):
        with mock.patch.object(modes, "detect_platform", return_value="nvidia"):
            self.assertEqual(modes.resolve_platform("auto"), "nvidia")
            self.assertEqual(modes.resolve_platform(""), "nvidia")
            self.assertEqual(modes.resolve_platform("qsv-quality"), "qsv-quality")
            self.assertEqual(modes.resolve_platform("nao-existe"), modes.DEFAULT_PLATFORM)

    def test_every_platform_has_its_profile(self):
        profiles = Path(__file__).resolve().parents[2] / "sickbeard" / "sma-h264" / "config"
        for platform, name in modes.PLATFORM_PROFILES.items():
            self.assertTrue((profiles / name).is_file(), f"{platform}: falta {name}")
        self.assertTrue((profiles / "autoProcess.anime.ini").is_file())

    def test_encoder_works_without_ffmpeg(self):
        with mock.patch.object(modes.shutil, "which", return_value=None):
            self.assertFalse(modes.encoder_works("h264_nvenc"))


class AppPlatformTests(unittest.TestCase):
    def setUp(self):
        try:
            from apptest import webapp
        except unittest.SkipTest:
            self.skipTest("flask indisponivel")
        self.webapp = webapp

    def test_automation_auto_is_detected_not_qsv(self):
        m = self.webapp._modes_module()
        with mock.patch.object(m, "detect_platform", return_value="macos"):
            self.assertEqual(self.webapp._auto_platform({"platform_target": ""}, {"platform_target": "auto"}), "macos")
            self.assertEqual(self.webapp._auto_platform({"platform_target": "cpu"}, {"platform_target": "auto"}), "cpu")

    def test_sonarr_config_ignores_profiles(self):
        cfg = self.webapp._sonarr_config({"sonarr_host": "", "sonarr_port": 8989, "sonarr_apikey": "K", "sonarr_ssl": False})
        self.assertEqual((cfg["sonarr_host"], cfg["sonarr_apikey"]), ("localhost", "K"))
        cfg = self.webapp._sonarr_config({"sonarr_host": "10.0.0.5", "sonarr_ssl": True})
        self.assertEqual((cfg["sonarr_host"], cfg["sonarr_ssl"]), ("10.0.0.5", True))


if __name__ == "__main__":
    unittest.main()
