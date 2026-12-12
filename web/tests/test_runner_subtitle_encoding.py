import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

import run_sma_series as runner  # noqa: E402

SRT_TEXT = "1\r\n00:00:20,792 --> 00:00:23,800\r\n1ª Temporada - Episódio 01\r\nTradução: ação\r\n"


class SubtitleEncodingTests(unittest.TestCase):
    """ffmpeg only reads text subtitles as UTF-8: a Windows-1252 .srt made SMA
    treat it as image-based (dvdsub) and the whole conversion failed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin = root / "origem"
        self.origin.mkdir()
        self.work = root / "work"
        self.video = self.origin / "Show.S01E01.mkv"
        self.video.write_bytes(b"x")

    def tearDown(self):
        self.tmp.cleanup()

    def _copy(self, name, data):
        src = self.origin / name
        src.write_bytes(data)
        copied = runner.copy_related_files(self.video, self.work)
        return src, self.work / name, copied

    def test_cp1252_srt_is_converted_to_utf8_in_copy_only(self):
        original = SRT_TEXT.encode("cp1252")
        src, dest, copied = self._copy("Show.S01E01.pt-br.srt", original)
        self.assertEqual(copied, [dest])
        self.assertEqual(dest.read_bytes().decode("utf-8"), SRT_TEXT)
        self.assertEqual(src.read_bytes(), original)  # o arquivo no Drive nao muda

    def test_utf8_srt_is_copied_unchanged(self):
        for data in (SRT_TEXT.encode("utf-8"), b"\xef\xbb\xbf" + SRT_TEXT.encode("utf-8")):
            with self.subTest(bom=data.startswith(b"\xef")):
                _, dest, _ = self._copy("Show.S01E01.pt-br.srt", data)
                self.assertEqual(dest.read_bytes(), data)
                dest.unlink()

    def test_utf16_srt_is_converted_to_utf8(self):
        _, dest, _ = self._copy("Show.S01E01.pt.srt", SRT_TEXT.encode("utf-16"))
        self.assertEqual(dest.read_bytes().decode("utf-8"), SRT_TEXT)

    def test_undefined_cp1252_bytes_fall_back_to_latin1(self):
        data = "Episódio".encode("latin-1") + b"\x81\n"
        _, dest, _ = self._copy("Show.S01E01.ass", data)
        self.assertEqual(dest.read_bytes().decode("utf-8"), data.decode("latin-1"))

    def test_binary_sidecars_are_not_touched(self):
        data = bytes(range(256))
        _, dest, _ = self._copy("Show.S01E01.sub", data)
        self.assertEqual(dest.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
