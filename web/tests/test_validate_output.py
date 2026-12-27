import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

from validate_output import (  # noqa: E402
    ValidationResult,
    base_mode,
    check_streams,
    decode_errors,
    expect_pt_subtitle,
    is_portuguese,
    probe,
    validate,
)


def mkprobe(duration, streams):
    return {"format": {"duration": str(duration)}, "streams": streams}


V = {"codec_type": "video", "codec_name": "h264"}
V_HEVC = {"codec_type": "video", "codec_name": "hevc"}
A_POR = {"codec_type": "audio", "tags": {"language": "por"}}
A_ENG = {"codec_type": "audio", "tags": {"language": "eng"}}
S_POR = {"codec_type": "subtitle", "tags": {"language": "por"}}


def chk(src, out, mode="full", src_size=1000, out_size=500, expect_pt_sub=False, **kwargs):
    return check_streams(src, out, mode=mode, src_size=src_size, out_size=out_size, expect_pt_sub=expect_pt_sub,
                         **kwargs)


class CheckStreamsTests(unittest.TestCase):
    def test_ok_full(self):
        r = chk(mkprobe(1320, [V, A_POR]), mkprobe(1321, [V, A_POR]))
        self.assertTrue(r.ok)
        self.assertIsNone(r.reason)

    def test_duration_tolerance_small_file(self):
        self.assertTrue(chk(mkprobe(60, [V, A_ENG]), mkprobe(64.9, [V, A_ENG])).ok)

    def test_duration_fail(self):
        r = chk(mkprobe(1320, [V, A_ENG]), mkprobe(1290, [V, A_ENG]))
        self.assertFalse(r.ok)
        self.assertFalse(r.checks["duration"])
        self.assertIn("duração", r.reason)

    def test_duration_pct_long_movie(self):
        self.assertTrue(chk(mkprobe(7200, [V, A_ENG]), mkprobe(7235, [V, A_ENG])).ok)

    def test_duration_unknown_fails(self):
        r = chk({"format": {}, "streams": [V, A_ENG]}, mkprobe(10, [V, A_ENG]))
        self.assertFalse(r.checks["duration"])

    def test_duration_from_streams(self):
        src = {"format": {}, "streams": [dict(V, duration="100"), A_ENG]}
        self.assertTrue(chk(src, mkprobe(100, [V, A_ENG])).checks["duration"])

    def test_audio_track_shorter_than_movie_fails(self):
        # Clayface 2026-12-11: both AAC tracks ended at 29:57 of a 1:48:54 movie (MKV DURATION tag)
        src = mkprobe(6534.6, [V, A_POR, A_ENG])
        short = {"codec_type": "audio", "tags": {"language": "por", "DURATION": "00:29:57.237000000"}}
        full = {"codec_type": "audio", "tags": {"language": "eng", "DURATION": "01:48:54.677000000"}}
        r = chk(src, mkprobe(6534.6, [V, short, full]))
        self.assertFalse(r.ok)
        self.assertFalse(r.checks["audio_duration"])
        self.assertIn("29:57", r.reason)

    def test_audio_track_duration_from_stream_field(self):
        src = mkprobe(1320, [V, A_POR])
        r = chk(src, mkprobe(1320, [V, dict(A_POR, duration="600.0")]))
        self.assertFalse(r.ok)

    def test_audio_track_full_length_ok(self):
        src = mkprobe(6534.6, [V, A_POR])
        a = {"codec_type": "audio", "tags": {"language": "por", "DURATION": "01:48:54.000000000"}}
        r = chk(src, mkprobe(6534.6, [V, a]))
        self.assertTrue(r.ok)
        self.assertTrue(r.checks["audio_duration"])

    def test_audio_track_short_in_source_too_is_ok(self):
        src_a = {"codec_type": "audio", "tags": {"language": "por", "DURATION": "00:30:00.000000000"}}
        out_a = {"codec_type": "audio", "tags": {"language": "por", "DURATION": "00:29:59.000000000"}}
        r = chk(mkprobe(6534.6, [V, src_a]), mkprobe(6534.6, [V, out_a]))
        self.assertTrue(r.ok)

    def test_audio_track_compared_with_same_language_in_source(self):
        # Daryl Dixon S01E03 2026-12-16: in the source the eng track already ends at 47:26 (like the video);
        # only the por track runs to 47:44. The eng output track must be compared with the eng source track.
        def a(lang, dur):
            return {"codec_type": "audio", "tags": {"language": lang, "DURATION": dur}}
        src = mkprobe(2864.064, [V, a("por", "00:47:44.064000000"), a("eng", "00:47:26.976000000")])
        out = mkprobe(2864.0, [V, a("por", "00:47:44.000000000"), a("eng", "00:47:26.900000000")])
        r = chk(src, out, mode="video+audio")
        self.assertTrue(r.checks["audio_duration"], r.reason)

    def test_audio_track_shorter_than_same_language_source_fails(self):
        def a(lang, dur):
            return {"codec_type": "audio", "tags": {"language": lang, "DURATION": dur}}
        src = mkprobe(2864.064, [V, a("por", "00:47:44.064000000"), a("eng", "00:47:26.976000000")])
        out = mkprobe(2864.0, [V, a("por", "00:47:44.000000000"), a("eng", "00:30:00.000000000")])
        r = chk(src, out, mode="video+audio")
        self.assertFalse(r.checks["audio_duration"])
        self.assertIn("áudio eng termina em 30:00, a origem tem 47:26", r.reason)

    def test_audio_portuguese_variants_match_each_other(self):
        def a(lang, dur):
            return {"codec_type": "audio", "tags": {"language": lang, "DURATION": dur}}
        src = mkprobe(2864.064, [V, a("pob", "00:47:26.976000000"), a("eng", "00:47:44.064000000")])
        out = mkprobe(2864.0, [V, a("por", "00:47:26.900000000"), a("eng", "00:47:44.000000000")])
        self.assertTrue(chk(src, out).checks["audio_duration"])

    def test_video_codec_must_be_h264_in_full(self):
        r = chk(mkprobe(100, [V, A_ENG]), mkprobe(100, [V_HEVC, A_ENG]))
        self.assertFalse(r.ok)
        self.assertFalse(r.checks["video"])

    def test_video_codec_free_in_audio_mode(self):
        self.assertTrue(chk(mkprobe(100, [V_HEVC, A_ENG]), mkprobe(100, [V_HEVC, A_ENG]), mode="audio").ok)

    def test_no_video_stream_fails_any_mode(self):
        self.assertFalse(chk(mkprobe(100, [V, A_ENG]), mkprobe(100, [A_ENG]), mode="audio").checks["video"])

    def test_por_audio_required_when_source_has_it(self):
        r = chk(mkprobe(100, [V, A_POR, A_ENG]), mkprobe(100, [V, A_ENG]))
        self.assertFalse(r.ok)
        self.assertFalse(r.checks["audio"])

    def test_por_audio_not_required_when_source_lacks_it(self):
        self.assertTrue(chk(mkprobe(100, [V, A_ENG]), mkprobe(100, [V, A_ENG])).ok)

    def test_output_with_only_the_portuguese_dub_fails(self):
        spa = {"codec_type": "audio", "tags": {"language": "spa"}}
        r = chk(mkprobe(100, [V, A_POR, spa]), mkprobe(100, [V, A_POR]))
        self.assertFalse(r.checks["audio"])
        self.assertIn("spa", r.reason)

    def test_dropping_some_dubs_is_ok(self):
        spa = {"codec_type": "audio", "tags": {"language": "spa"}}
        self.assertTrue(chk(mkprobe(100, [V, A_POR, A_ENG, spa]), mkprobe(100, [V, A_POR, A_ENG])).ok)

    def test_untagged_source_track_is_not_a_lost_language(self):
        und = {"codec_type": "audio", "tags": {"language": "und"}}
        self.assertTrue(chk(mkprobe(100, [V, A_POR, und, {"codec_type": "audio"}]), mkprobe(100, [V, A_POR])).ok)

    def test_no_audio_at_all_fails(self):
        self.assertFalse(chk(mkprobe(100, [V, A_ENG]), mkprobe(100, [V])).checks["audio"])

    def test_pt_sub_required_when_expected(self):
        r = chk(mkprobe(100, [V, A_ENG]), mkprobe(100, [V, A_ENG]), expect_pt_sub=True)
        self.assertFalse(r.checks["subtitle"])
        self.assertTrue(chk(mkprobe(100, [V, A_ENG]), mkprobe(100, [V, A_ENG, S_POR]), expect_pt_sub=True).ok)

    def test_size_full_must_shrink(self):
        self.assertFalse(chk(mkprobe(100, [V, A_ENG]), mkprobe(100, [V, A_ENG]), out_size=1000).ok)

    def test_size_non_h264_source_may_grow_up_to_50pct(self):
        """HEVC -> H.264 is for compatibility; it often grows."""
        src, out = mkprobe(100, [V_HEVC, A_ENG]), mkprobe(100, [V, A_ENG])
        self.assertTrue(chk(src, out, src_size=1000, out_size=1500).ok)
        self.assertFalse(chk(src, out, src_size=1000, out_size=1501).ok)

    def test_size_h264_source_must_shrink(self):
        self.assertFalse(chk(mkprobe(100, [V, A_ENG]), mkprobe(100, [V, A_ENG]), src_size=1000, out_size=1001).ok)

    def test_size_copied_video_may_grow_up_to_1pct(self):
        """Issue #17: SMA copied the h264 video; remuxing alone made the file 0.13% bigger."""
        src = out = mkprobe(100, [V, A_ENG])
        for mode in ("video+legendas", "full"):
            self.assertTrue(chk(src, out, mode=mode, out_size=1010, video_copied=True).ok, mode)
            self.assertFalse(chk(src, out, mode=mode, out_size=1011, video_copied=True).ok, mode)
            self.assertFalse(chk(src, out, mode=mode, out_size=1001, video_copied=False).ok, mode)

    def test_copied_video_does_not_change_the_other_size_rules(self):
        h264 = mkprobe(100, [V, A_ENG])
        self.assertTrue(chk(h264, h264, mode="legendas", out_size=1020, video_copied=True).ok)
        self.assertFalse(chk(mkprobe(100, [V_HEVC, A_ENG]), mkprobe(100, [V_HEVC, A_ENG]), video_copied=True).ok)

    def test_size_legendas_allows_2pct(self):
        src, out = mkprobe(100, [V, A_ENG]), mkprobe(100, [V, A_ENG])
        self.assertTrue(chk(src, out, mode="legendas", out_size=1020).ok)
        self.assertFalse(chk(src, out, mode="legendas", out_size=1021).ok)

    def test_combined_modes_with_video_must_shrink_and_be_h264(self):
        src = mkprobe(100, [V, A_ENG])
        for mode in ("video+legendas", "video+audio-anime"):
            self.assertFalse(chk(src, mkprobe(100, [V, A_ENG]), mode=mode, out_size=1000).ok, mode)
            self.assertFalse(chk(src, mkprobe(100, [V_HEVC, A_ENG]), mode=mode).ok, mode)
            self.assertTrue(chk(src, mkprobe(100, [V, A_ENG]), mode=mode).ok, mode)

    def test_combined_mode_without_video_allows_2pct(self):
        src, out = mkprobe(100, [V, A_ENG]), mkprobe(100, [V, A_ENG])
        self.assertTrue(chk(src, out, mode="audio+legendas", out_size=1020).ok)
        self.assertFalse(chk(src, out, mode="audio+legendas", out_size=1021).ok)

    def test_base_mode(self):
        self.assertEqual(base_mode("legendas-anime"), "legendas")
        self.assertEqual(base_mode(""), "full")

    def test_to_event(self):
        ev = chk(mkprobe(100, [V, A_ENG]), mkprobe(100, [V, A_ENG])).to_event()
        self.assertIs(ev["ok"], True)
        self.assertIn("checks", ev)

    def test_is_portuguese(self):
        self.assertTrue(is_portuguese({"tags": {"language": "pt-BR"}}))
        self.assertFalse(is_portuguese({"tags": {"language": "eng"}}))
        self.assertIsInstance(ValidationResult(True, None, {}), ValidationResult)


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg ausente")
class MediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())

        def make(name, duration):
            path = cls.tmp / name
            _ffmpeg("-f", "lavfi", "-i", f"testsrc=duration={duration}:size=320x240:rate=25",
                    "-f", "lavfi", "-i", f"sine=duration={duration}",
                    "-c:v", "libx264", "-c:a", "aac", "-metadata:s:a:0", "language=por", "-shortest", str(path))
            return path

        cls.good = make("good.mkv", 30)
        cls.short = make("short.mkv", 8)
        data = cls.good.read_bytes()
        cls.trunc = cls.tmp / "truncated.mkv"
        cls.trunc.write_bytes(data[: int(len(data) * 0.6)])
        cls.ini_subs = cls.tmp / "subs.ini"
        cls.ini_subs.write_text("[Subtitle]\nembed-subs = True\n", encoding="utf-8")
        cls.ini_no_subs = cls.tmp / "nosubs.ini"
        cls.ini_no_subs.write_text("[Subtitle]\nembed-subs = False\n", encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_probe_reads_streams(self):
        self.assertEqual({s["codec_type"] for s in probe(self.good)["streams"]}, {"video", "audio"})

    def test_decode_clean(self):
        self.assertEqual(decode_errors(self.good, 30), [])

    def test_decode_short_file_offsets(self):
        self.assertEqual(decode_errors(self.short, 8), [])

    def test_decode_truncated_reports(self):
        self.assertNotEqual(decode_errors(self.trunc, 30), [])

    def test_validate_same_file_size_fails_full(self):
        r = validate(self.good, self.good, mode="full", profile_ini=self.ini_no_subs, sidecars=[])
        self.assertFalse(r.checks["size"])
        self.assertTrue(r.checks["decode"])
        self.assertTrue(r.checks["duration"])

    def test_validate_truncated_output_fails(self):
        r = validate(self.good, self.trunc, mode="full", profile_ini=self.ini_no_subs, sidecars=[])
        self.assertFalse(r.ok)

    def test_expect_pt_sub_ignores_portugal_title(self):
        src = {"streams": [{"codec_type": "subtitle", "tags": {"language": "por", "title": "Portuguese (Portugal)"}}]}
        self.assertFalse(expect_pt_subtitle(src, [], self.ini_subs))

    def test_expect_pt_sub_matches_custom_py_pt_pt_rules(self):
        for title in ("Português (PT)", "pt_pt", "PT PT"):
            src = {"streams": [{"codec_type": "subtitle", "tags": {"language": "por", "title": title}}]}
            self.assertFalse(expect_pt_subtitle(src, [], self.ini_subs), title)
        src = {"streams": [{"codec_type": "subtitle", "tags": {"language": "pt-pt"}}]}
        self.assertFalse(expect_pt_subtitle(src, [], self.ini_subs))

    def test_expect_pt_sub_brazil_stream(self):
        src = {"streams": [{"codec_type": "subtitle", "tags": {"language": "por", "title": "Brazilian"}}]}
        self.assertTrue(expect_pt_subtitle(src, [], self.ini_subs))

    def test_expect_pt_sub_sidecar(self):
        self.assertTrue(expect_pt_subtitle({"streams": []}, [Path("Show.S01E01.pt-br.srt")], self.ini_subs))
        self.assertFalse(expect_pt_subtitle({"streams": []}, [Path("Show.S01E01.pt-pt.srt")], self.ini_subs))

    def test_expect_pt_sub_disabled_profile(self):
        src = {"streams": [{"codec_type": "subtitle", "tags": {"language": "por"}}]}
        self.assertFalse(expect_pt_subtitle(src, [], self.ini_no_subs))


if __name__ == "__main__":
    unittest.main()


class DecodeNoiseTests(unittest.TestCase):
    """The decode check writes to ffmpeg's null muxer; its timestamp complaints are about the
    check's own output after the seek, not about the file."""

    def _run(self, stderr):
        from unittest import mock
        done = subprocess.CompletedProcess([], 0, stdout="", stderr=stderr)
        with mock.patch("validate_output.subprocess.run", return_value=done):
            return decode_errors(Path("x.mkv"), 600)

    def test_null_muxer_dts_warning_is_ignored(self):
        line = ("[null @ 0000024eb562f1c0] Application provided invalid, non monotonically "
                "increasing dts to muxer in stream 0: 3 >= 3\n")
        self.assertEqual(self._run(line), [])

    def test_real_decode_error_still_reported(self):
        out = self._run("[null @ 0x1] Application provided invalid, non monotonically increasing dts "
                        "to muxer in stream 0: 4 >= 4\n[h264 @ 0x2] error while decoding MB 10 20\n")
        self.assertEqual(out, ["[h264 @ 0x2] error while decoding MB 10 20"] * 3)

    def test_repeat_summary_of_ignored_warning_is_ignored(self):
        out = self._run("[null @ 0x1] Application provided invalid, non monotonically increasing dts "
                        "to muxer in stream 0: 3 >= 3\n    Last message repeated 1 times\n")
        self.assertEqual(out, [])

    def test_repeat_summary_of_real_error_is_kept(self):
        out = self._run("[h264 @ 0x2] error while decoding MB 10 20\n    Last message repeated 2 times\n")
        self.assertIn("Last message repeated 2 times", out)
