import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

import run_sma_series as runner  # noqa: E402

SRC = Path("City.of.God.The.Fight.Rages.On.S02E04.Episode.4.WEBDL-1080p.-C76.mkv")


def name(x, y):
    return runner.build_release_name(SRC, {"x": x, "y": y, "options": {"video": {"codec": "h264"},
                                                                        "audio": [{"codec": "aac", "channels": 2}]}})


class ResolutionLabelTests(unittest.TestCase):
    """Sonarr parses the label: a cropped 1920x960 named "960p" became WEBDL-720p and triggered an upgrade."""

    def test_standard_labels(self):
        self.assertEqual(runner.standard_resolution(1920, 960), "1080p")
        self.assertEqual(runner.standard_resolution(1920, 800), "1080p")
        self.assertEqual(runner.standard_resolution(1920, 1080), "1080p")
        self.assertEqual(runner.standard_resolution(1440, 1080), "1080p")
        self.assertEqual(runner.standard_resolution(1280, 536), "720p")
        self.assertEqual(runner.standard_resolution(960, 720), "720p")
        self.assertEqual(runner.standard_resolution(3840, 1600), "2160p")
        self.assertEqual(runner.standard_resolution(720, 576), "576p")
        self.assertEqual(runner.standard_resolution(640, 480), "480p")
        self.assertEqual(runner.standard_resolution(0, 0), "1080p")

    def test_release_name_uses_standard_label(self):
        self.assertIn(".1080p.WEB-DL.", name(1920, 960))
        self.assertNotIn("960p", name(1920, 960))
        self.assertIn(".720p.", name(1280, 536))


if __name__ == "__main__":
    unittest.main()


class PlaceOutputTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp())
        self.out = self.tmp / "Show.S01E02.WEB-DL.mkv"
        self.out.write_bytes(b"novo")
        self.wanted = self.tmp / "Show.S01E02.1080p-FeliX.mkv"
        self.wanted.write_bytes(b"sobra de uma tentativa que falhou no envio")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scratch_dir_replaces_leftover(self):
        """A failed upload leaves the converted file in convertidos/; the retry must not become .v2."""
        placed = runner.place_output(self.out, self.wanted, replace_existing=True)
        self.assertEqual(placed, self.wanted)
        self.assertEqual(self.wanted.read_bytes(), b"novo")
        self.assertFalse(self.out.exists())

    def test_other_dirs_keep_existing_file(self):
        placed = runner.place_output(self.out, self.wanted, replace_existing=False)
        self.assertEqual(placed.name, "Show.S01E02.1080p-FeliX.v2.mkv")
        self.assertEqual(self.wanted.read_bytes(), b"sobra de uma tentativa que falhou no envio")
