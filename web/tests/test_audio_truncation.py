"""Issue #12: ffmpeg 9.0.x is refused and the library can be audited for truncated audio."""
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

import audit_audio  # noqa: E402
import precheck  # noqa: E402
import run_sma_series as runner  # noqa: E402


class FfmpegVersionTests(unittest.TestCase):
    def test_broken_versions(self):
        for line in ("ffmpeg version 9.0.1-essentials_build-www.gyan.dev Copyright", "ffmpeg version 9.0 Copyright",
                     "ffmpeg version n9.0.2-3-gabc Copyright"):
            self.assertTrue(precheck.is_broken_ffmpeg(line), line)

    def test_good_versions(self):
        for line in ("ffmpeg version n9.1-34-g0cad0744d7-20261211 Copyright", "ffmpeg version 8.1.2 Copyright",
                     "ffmpeg version 19.0.1", "ffmpeg version 7.1.6-0+deb13u1", "ffmpeg version N-119000-g9.0", ""):
            self.assertFalse(precheck.is_broken_ffmpeg(line), line)

    def test_unavailable_ffmpeg_is_not_reported_as_broken(self):
        self.assertEqual(precheck.ffmpeg_version_line("ffmpeg-que-nao-existe"), "")

    def test_runner_stops_before_converting(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "manual.py").write_text("")
            argv = ["run_sma_series.py", "--sma-root", tmp, "--python", sys.executable, "--platform-target", "cpu",
                    "--mode", "full", "--input", tmp]
            out = io.StringIO()
            with mock.patch.object(sys, "argv", argv), redirect_stdout(out), \
                    mock.patch.object(runner, "load_runner_config", return_value={}), \
                    mock.patch.object(runner, "ffmpeg_version_line", return_value="ffmpeg version 9.0.1") as line, \
                    mock.patch.object(runner, "run_cloud_workflow") as cloud, \
                    mock.patch.object(runner, "iter_videos") as videos:
                self.assertEqual(runner.main(), 1)
        line.assert_called_once_with("ffmpeg")
        cloud.assert_not_called()
        videos.assert_not_called()
        self.assertIn("9.0", out.getvalue())


def info(video, *audios):
    def tag(sec):
        return "%02d:%02d:%06.3f" % (sec // 3600, sec % 3600 // 60, sec % 60)
    streams = [{"codec_type": "video", "tags": {"DURATION": tag(video)}}]
    streams += [{"codec_type": "audio", "tags": {"language": lang, **({"DURATION": tag(d)} if d is not None else {})}}
                for lang, d in audios]
    return {"format": {"duration": str(video)}, "streams": streams}


class AuditTests(unittest.TestCase):
    def test_truncated_tracks(self):
        found, unknown = audit_audio.short_tracks(info(6814, ("por", 2088), ("eng", 2088)))
        self.assertEqual([lang for lang, _ in found], ["por", "eng"])
        self.assertFalse(unknown)

    def test_only_one_track_truncated(self):
        self.assertEqual(audit_audio.short_tracks(info(3557, ("por", 3557), ("eng", 1922))), ([("eng", 1922.0)], False))

    def test_complete_and_small_difference(self):
        self.assertEqual(audit_audio.short_tracks(info(3600, ("por", 3600), ("eng", 3575))), ([], False))

    def test_unknown_duration_and_missing_audio_are_not_reported_as_ok(self):
        self.assertEqual(audit_audio.short_tracks(info(3600, ("por", None))), ([], True))
        self.assertEqual(audit_audio.short_tracks(info(3600)), ([], True))

    def test_main_scans_only_tagged_files_and_sets_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("Ruim-FeliX.mkv", "Bom-FeliX.mkv", "Outro.mkv", "Quebrado-FeliX.mkv"):
                (Path(tmp) / name).write_bytes(b"x")

            def fake(path, _ffprobe="ffprobe"):
                if path.name.startswith("Quebrado"):
                    raise RuntimeError("ffprobe falhou")
                return info(3600, ("por", 60 if path.name.startswith("Ruim") else 3600))
            out = io.StringIO()
            with mock.patch.object(audit_audio, "probe", side_effect=fake), redirect_stdout(out):
                self.assertEqual(audit_audio.main([tmp, "--tag=-FeliX"]), 1)
        text = out.getvalue()
        self.assertIn("CURTO Ruim-FeliX.mkv", text)
        self.assertIn("? Quebrado-FeliX.mkv", text)
        self.assertNotIn("Outro", text)
        self.assertIn("3 arquivos, 1 com áudio curto, 1 sem conclusão", text)


if __name__ == "__main__":
    unittest.main()
