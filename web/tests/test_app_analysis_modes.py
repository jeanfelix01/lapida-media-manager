import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from apptest import webapp  # noqa: E402
except ImportError as exc:  # Flask missing in this interpreter
    raise unittest.SkipTest(f"flask indisponivel: {exc}")

TARGET = {"video_codecs": ["h264"], "max_bitrate": 2500, "max_width": 0, "audio_codecs": ["aac"],
          "audio_langs": ["por", "eng"], "max_channels": 2, "sub_langs": ["por"], "sub_codecs": ["srt"]}

V_OK = {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "bit_rate": "2000000"}
V_BIG = {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "bit_rate": "8000000"}
A_OK = {"codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"language": "por"}}
A_BAD = {"codec_type": "audio", "codec_name": "eac3", "channels": 6, "tags": {"language": "por"}}


def sub(lang, title="", forced=False, sdh=False, codec="subrip"):
    return {"codec_type": "subtitle", "codec_name": codec, "tags": {"language": lang, "title": title},
            "disposition": {"forced": int(forced), "hearing_impaired": int(sdh)}}


PT = sub("por", "Brazilian")
PT_FORCED = sub("por", "Brazilian (Forced)", forced=True)


class AnalysisModeTests(unittest.TestCase):
    def analyze(self, streams, anime=False, name="Show.S01E01.mkv"):
        probe = {"format": {"duration": "1000", "bit_rate": "2200000"}, "streams": streams}
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / name
            f.write_bytes(b"x")
            with mock.patch.object(webapp, "_run_ffprobe", return_value=probe), \
                    mock.patch.object(webapp, "_run_ffprobe_cached", return_value=probe), \
                    mock.patch.object(webapp, "_is_anime", return_value=anime):
                return webapp._analyze_file_cached(f, TARGET)

    def test_counts_subtitles_the_cleanup_removes(self):
        r = self.analyze([V_OK, A_OK, PT, PT_FORCED, sub("ara"), sub("ces"), sub("por", "SDH", sdh=True)])
        self.assertEqual((r["subtitle"]["removed"], r["subtitle"]["internal_pt"]), (3, True))
        r = self.analyze([V_OK, A_OK, sub("eng")])
        self.assertEqual((r["subtitle"]["removed"], r["subtitle"]["internal_pt"]), (1, False))

    def test_video_carries_profile_crf(self):
        probe = {"format": {"duration": "1000", "bit_rate": "2200000"}, "streams": [V_BIG, A_OK, PT]}
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "Show.S01E01.mkv"
            f.write_bytes(b"x")
            with mock.patch.object(webapp, "_run_ffprobe", return_value=probe), \
                    mock.patch.object(webapp, "_run_ffprobe_cached", return_value=probe), \
                    mock.patch.object(webapp, "_is_anime", return_value=False):
                r = webapp._analyze_file_cached(f, dict(TARGET, crf=26))
        self.assertEqual(r["video"]["crf"], 26)

    def test_clean_file_is_skipped(self):
        self.assertTrue(self.analyze([V_OK, A_OK, PT, PT_FORCED])["skip"])

    def test_extra_languages_need_subtitles(self):
        r = self.analyze([V_OK, A_OK, PT, PT_FORCED, sub("ara"), sub("ces")])
        self.assertEqual(r["recommended_mode"], "legendas")

    def test_sdh_and_portugal_and_duplicates_need_subtitles(self):
        for extra in (sub("por", "SDH", sdh=True), sub("por", "European"), sub("por", "Brazilian")):
            self.assertEqual(self.analyze([V_OK, A_OK, PT, extra])["recommended_mode"], "legendas", extra)

    def test_video_and_extra_subtitles(self):
        r = self.analyze([V_BIG, A_OK, PT, sub("eng")])
        self.assertEqual(r["recommended_mode"], "video+legendas")

    def test_audio_and_missing_subtitle(self):
        self.assertEqual(self.analyze([V_OK, A_BAD, sub("eng")])["recommended_mode"], "audio+legendas")

    def test_video_and_audio_with_clean_subtitles(self):
        self.assertEqual(self.analyze([V_BIG, A_BAD, PT])["recommended_mode"], "video+audio")

    def test_all_three_is_full(self):
        self.assertEqual(self.analyze([V_BIG, A_BAD, sub("eng")])["recommended_mode"], "full")

    def test_anime_keeps_english_and_japanese(self):
        r = self.analyze([V_BIG, A_OK, PT, sub("eng"), sub("jpn", codec="ass")], anime=True)
        self.assertEqual(r["recommended_mode"], "video-anime")

    def test_unreadable_subtitle_needs_cleanup(self):
        r = self.analyze([V_OK, A_OK, PT, sub("eng", "English [CC]", codec="unknown")], anime=True)
        self.assertEqual(r["recommended_mode"], "legendas-anime")
        self.assertEqual(r["subtitle"]["removed"], 1)

    def test_anime_extra_language_needs_subtitles(self):
        r = self.analyze([V_OK, A_OK, PT, sub("spa")], anime=True)
        self.assertEqual(r["recommended_mode"], "legendas-anime")


    def test_audio_already_aac_stereo_in_other_language_is_ok(self):
        a_jpn = {"codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"language": "jpn"}}
        self.assertTrue(self.analyze([V_OK, a_jpn, PT], anime=True)["skip"])
        self.assertEqual(self.analyze([V_BIG, a_jpn, PT])["recommended_mode"], "video")

    def test_other_language_audio_needing_work_still_converts(self):
        a_jpn_51 = {"codec_type": "audio", "codec_name": "aac", "channels": 6, "tags": {"language": "jpn"}}
        a_spa_eac3 = {"codec_type": "audio", "codec_name": "eac3", "channels": 2, "tags": {"language": "spa"}}
        a_jpn = {"codec_type": "audio", "codec_name": "aac", "channels": 2, "tags": {"language": "jpn"}}
        self.assertEqual(self.analyze([V_OK, a_jpn_51, PT])["recommended_mode"], "audio")
        self.assertEqual(self.analyze([V_OK, a_jpn, a_spa_eac3, PT])["recommended_mode"], "audio")

    def test_surround_track_next_to_a_stereo_one_needs_audio(self):
        """Issue #21: the stereo track made the audio "ok" and the 5.1 one was copied to the output."""
        for codec, lang in (("aac", "eng"), ("eac3", "eng"), ("eac3", "spa")):
            surround = {"codec_type": "audio", "codec_name": codec, "channels": 6, "tags": {"language": lang}}
            for streams in ([V_OK, A_OK, surround, PT], [V_OK, surround, A_OK, PT]):
                r = self.analyze(streams)
                self.assertEqual(r["recommended_mode"], "audio", (codec, lang))
                self.assertIn("canais", r["audio"]["reason"])

    def test_extra_stereo_or_unknown_track_does_not_need_audio(self):
        for channels in (2, None):
            extra = {"codec_type": "audio", "codec_name": "ac3", "channels": channels, "tags": {"language": "eng"}}
            self.assertTrue(self.analyze([V_OK, A_OK, extra, PT])["skip"], channels)


class ActiveJobModeTests(unittest.TestCase):
    def test_active_job_reports_its_mode(self):
        job = {"running": True, "start_time": 1.0, "cmd": ["py", "run.py", "--mode=video+legendas", "--x"]}
        with mock.patch.dict(webapp.jobs, {"j1": job}, clear=True):
            body = webapp.app.test_client().get("/api/active-job").get_json()
        self.assertEqual(body["mode"], "video+legendas")

    def test_job_without_mode_argument(self):
        with mock.patch.dict(webapp.jobs, {"j1": {"running": True, "start_time": 1.0, "cmd": ["py"]}}, clear=True):
            body = webapp.app.test_client().get("/api/active-job").get_json()
        self.assertIsNone(body["mode"])


if __name__ == "__main__":
    unittest.main()
