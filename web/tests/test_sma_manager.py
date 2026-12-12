"""sma_manager: reading the conversion plan printed by SMA's manual.py -oo."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

import sma_manager  # noqa: E402


class ParsePlanTests(unittest.TestCase):
    def test_posix_paths(self):
        out = 'Options only mode enabled\n\n{\n  "output": {"source": ["/tmp/a.mkv"]},\n' \
              '  "ffmpeg_commands": ["ffmpeg -i /tmp/a.mkv -c:s:0 copy -y /tmp/b.mkv"]\n}\n'
        plan = sma_manager.parse_plan(out)
        self.assertEqual(plan["output"]["source"], ["/tmp/a.mkv"])
        self.assertIn("-c:s:0 copy", plan["ffmpeg_commands"][0])

    def test_windows_paths_without_escape(self):
        # what manual.py prints on Windows: backslashes are not escaped (invalid JSON)
        out = 'Loading config file C:\\x\\a.ini.\nOptions only mode enabled\n\n\n{\n' \
              '    "output": {"source": ["C:\\Users\\Home\\AppData\\Local\\Temp\\tmp4m1\\Smoke.S01E01.mkv"]},\n' \
              '    "ffmpeg_commands": ["C:\\ProgramData\\bin\\ffmpeg.exe -i \\"C:\\Users\\a b.mkv\\" -c:s:0 copy -y C:\\Users\\b.mkv"]\n}\n'
        plan = sma_manager.parse_plan(out)
        self.assertEqual(plan["output"]["source"], ["C:\\Users\\Home\\AppData\\Local\\Temp\\tmp4m1\\Smoke.S01E01.mkv"])
        self.assertIn("-c:s:0 copy", plan["ffmpeg_commands"][0])
        self.assertIn('"C:\\Users\\a b.mkv"', plan["ffmpeg_commands"][0])

    def test_no_plan(self):
        with self.assertRaises(ValueError):
            sma_manager.parse_plan("Traceback (most recent call last):\n  boom\n")


if __name__ == "__main__":
    unittest.main()
