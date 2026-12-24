"""5.1 -> stereo filter of the profiles (issue #12): every channel is heard, level kept, no clipping."""
import array
import configparser
import shutil
import subprocess
import unittest
from pathlib import Path

SMA = Path(__file__).resolve().parents[2] / "sickbeard" / "sma-h264"


def six_to_two(ini: Path) -> str:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read(ini, encoding="utf-8-sig")
    return parser["Audio.ChannelFilters"]["6-2"]


class DownmixTests(unittest.TestCase):
    def test_profiles_match_the_standard(self):
        standard = six_to_two(SMA / "padrao.ini")
        for ini in sorted((SMA / "config").glob("autoProcess*.ini")):
            self.assertEqual(six_to_two(ini), standard, ini.name)

    def peaks(self, layout: str, active: set, amplitude: float) -> tuple:
        exprs = "|".join(f"{amplitude}*sin(2*PI*440*t)" if i in active else "0" for i in range(6))
        chain = f"aevalsrc='{exprs}':c={layout}:d=1:s=48000,{six_to_two(SMA / 'padrao.ini')}"
        raw = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", chain, "-f", "f32le", "-"],
                             capture_output=True, check=True).stdout
        samples = array.array("f", raw)[9600:]  # skips the limiter's attack
        return max(map(abs, samples[0::2])), max(map(abs, samples[1::2]))

    @unittest.skipUnless(shutil.which("ffmpeg"), "sem ffmpeg")
    def test_levels_in_both_layouts(self):
        # FL FR FC LFE (BL|SL) (BR|SR)
        expected = {0: (0.2, 0), 1: (0, 0.2), 2: (0.1414, 0.1414), 4: (0.1414, 0), 5: (0, 0.1414)}
        for layout in ("5.1", "5.1(side)"):
            for channel, (left, right) in expected.items():
                got = self.peaks(layout, {channel}, 0.2)
                self.assertAlmostEqual(got[0], left, delta=0.005, msg=f"{layout} canal {channel}")
                self.assertAlmostEqual(got[1], right, delta=0.005, msg=f"{layout} canal {channel}")

    @unittest.skipUnless(shutil.which("ffmpeg"), "sem ffmpeg")
    def test_loud_channels_do_not_clip(self):
        self.assertLessEqual(max(self.peaks("5.1(side)", {0, 1, 2, 4, 5}, 0.9)), 0.9)


if __name__ == "__main__":
    unittest.main()
