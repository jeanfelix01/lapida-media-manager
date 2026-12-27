"""Issue #23: a converted audio track never gets a higher bitrate than its source track.

Runs the installed SMA (sma-patches/03) on generated samples; skipped where SMA or ffmpeg is missing.
"""
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SICKBEARD = Path(__file__).resolve().parents[2] / "sickbeard"
sys.path.insert(0, str(SICKBEARD))

import sma_manager  # noqa: E402
import validate_output  # noqa: E402

PROFILE = SICKBEARD / "sma-h264" / "config" / "autoProcess.qsv.fast.ini"
READY = bool(shutil.which("ffmpeg") and shutil.which("ffprobe") and sma_manager.venv_python().is_file())


def run(*cmd, **kwargs):
    return subprocess.run([str(c) for c in cmd], check=True, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180, **kwargs)


@unittest.skipUnless(READY, "SMA ou ffmpeg ausente")
class AudioBitrateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mm-abr-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def sample(self, tracks, tags=True, seconds=10):
        """h264 (copied by the profile) + one noise track per (codec, channels, kbps, language)."""
        path = self.tmp / "Sample.2020.mkv"
        cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=duration={seconds}:size=640x360:rate=24"]
        for _, channels, _, _ in tracks:
            layout = {2: "stereo", 6: "5.1"}[channels]
            noise = "|".join(f"0.3*(random({i})*2-1)" for i in range(channels))
            cmd += ["-f", "lavfi", "-i", f"aevalsrc='{noise}':c={layout}:d={seconds}:s=48000"]
        cmd += ["-map", "0:v"]
        for i in range(len(tracks)):
            cmd += ["-map", f"{i + 1}:a"]
        cmd += ["-c:v", "libx264", "-preset", "superfast", "-profile:v", "high", "-pix_fmt", "yuv420p", "-b:v", "1500k"]
        for i, (codec, _, kbps, lang) in enumerate(tracks):
            cmd += [f"-c:a:{i}", codec, f"-b:a:{i}", f"{kbps}k", f"-metadata:s:a:{i}", f"language={lang}"]
            if tags:  # what mkvmerge writes; an .mkv made by ffmpeg has no bitrate for AAC
                cmd += [f"-metadata:s:a:{i}", f"BPS={kbps * 1000}"]
        run(*cmd, path)
        return path

    def rates(self, sample):
        """kbps SMA asks for each audio track, from the plan (nothing is converted)."""
        out = run(sma_manager.venv_python(), "manual.py", "-a", "-oo", "-c", PROFILE, "-i", sample,
                  cwd=sma_manager.SMA_DIR).stdout
        command = " ".join(sma_manager.parse_plan(out)["ffmpeg_commands"])
        return [int(kbps) for kbps in re.findall(r"-b:a:\d+ (\d+)k", command)]

    def test_capped_at_the_tagged_source_rate(self):
        self.assertEqual(self.rates(self.sample([("aac", 6, 224, "eng"), ("aac", 2, 212, "por")])), [224, 212])

    def test_higher_source_keeps_the_profile_rate(self):
        self.assertEqual(self.rates(self.sample([("ac3", 6, 448, "por")])), [256])

    def test_source_without_a_rate_is_measured(self):
        [rate] = self.rates(self.sample([("aac", 2, 128, "por")], tags=False))
        self.assertAlmostEqual(rate, 128, delta=10)

    def test_copied_video_passes_the_size_check(self):
        # long enough for the ~160 KB SMA adds to any .mkv not to matter
        source = self.sample([("aac", 6, 224, "eng"), ("aac", 2, 212, "por")], seconds=120)
        original = self.tmp / "original.mkv"
        shutil.copy2(source, original)
        out = self.tmp / "out"
        out.mkdir()
        run(sma_manager.venv_python(), "manual.py", "-a", "-nd", "-c", PROFILE, "-i", source, "-m", out,
            cwd=sma_manager.SMA_DIR)
        [converted] = out.glob("*.mkv")
        result = validate_output.validate(original, converted, mode="full", profile_ini=PROFILE, sidecars=[],
                                          video_copied=True)
        self.assertTrue(result.ok, result.reason)


if __name__ == "__main__":
    unittest.main()
