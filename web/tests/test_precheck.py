import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

from precheck import (  # noqa: E402
    check_before_convert,
    late_sidecar,
    profile_subtitle_languages,
    subtitle_end,
    unreadable_subtitles,
    webvtt_extractions,
)

SRT = """1
00:00:00,084 --> 00:00:02,293
Anteriormente

656
00:46:16,710 --> 00:46:19,002
D. Gibbons é um homem mau.
"""

VTT = """WEBVTT

00:01.000 --> 00:04.500
curta

01:02:03.250 --> 01:02:05.750
longa
"""

ASS = """[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.50,Default,,0,0,0,,a
Dialogue: 0,0:44:10.00,0:44:12.40,Default,,0,0,0,,b
"""


def track(tid, lang="por", name="Portuguese", codec_id="S_TEXT/WEBVTT", forced=False, hi=False, ietf="pt-BR",
          default=False):
    return {"id": tid, "type": "subtitles", "properties": {
        "codec_id": codec_id, "language": lang, "language_ietf": ietf, "track_name": name,
        "forced_track": forced, "flag_hearing_impaired": hi, "default_track": default}}


class SubtitleEndTests(unittest.TestCase):
    def test_srt(self):
        self.assertAlmostEqual(subtitle_end(SRT), 2779.002)

    def test_vtt_with_and_without_hours(self):
        self.assertAlmostEqual(subtitle_end(VTT), 3725.75)

    def test_ass(self):
        self.assertAlmostEqual(subtitle_end(ASS), 2652.4)

    def test_no_cues(self):
        self.assertIsNone(subtitle_end("nada aqui"))


class LateSidecarTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _srt(self, name, text=SRT):
        p = self.dir / name
        p.write_text(text, encoding="utf-8")
        return p

    def test_sidecar_ending_after_video_is_reported(self):
        # FlashForward S01E02 2026-12-15: the .pt-br.srt was timed for another cut (46:19 x 44:29)
        msg = late_sidecar([self._srt("ep.pt-br.srt")], 2668.958)
        self.assertIn("ep.pt-br.srt", msg)
        self.assertIn("46:19", msg)
        self.assertIn("44:28", msg)

    def test_sidecar_within_tolerance_is_ok(self):
        self.assertIsNone(late_sidecar([self._srt("ep.pt-br.srt")], 2776.0))

    def test_non_text_sidecar_is_ignored(self):
        p = self.dir / "ep.idx"
        p.write_bytes(b"\x00\x01")
        self.assertIsNone(late_sidecar([p], 100.0))

    def test_unknown_duration_skips(self):
        self.assertIsNone(late_sidecar([self._srt("ep.pt-br.srt")], None))


class UnreadableSubtitleTests(unittest.TestCase):
    def test_streams_without_codec_name(self):
        info = {"streams": [
            {"index": 0, "codec_type": "video", "codec_name": "h264"},
            {"index": 2, "codec_type": "subtitle", "tags": {"language": "por"}},
            {"index": 3, "codec_type": "subtitle", "codec_name": "subrip"},
            {"index": 4, "codec_type": "subtitle", "codec_name": "unknown"},
        ]}
        self.assertEqual([s["index"] for s in unreadable_subtitles(info)], [2, 4])


class WebvttExtractionTests(unittest.TestCase):
    def test_only_profile_languages_with_dispositions_in_name(self):
        # City of God S02E06 2026-12-15: 37 S_TEXT/WEBVTT tracks, ffmpeg 9.1 reads none of them
        info = {"tracks": [
            {"id": 0, "type": "video", "properties": {"codec_id": "V_MPEG4/ISO/AVC"}},
            track(2), track(3, name="Portuguese (CC)", hi=True), track(4, lang="bul", name="Bulgarian", ietf="bg"),
            track(5, name="Portuguese [Forced]", forced=True),
        ]}
        self.assertEqual(webvtt_extractions(info, "ep", {"por"}), [
            (2, "ep.por.2.vtt"), (3, "ep.por.3.cc.vtt"), (5, "ep.por.5.forced.vtt")])

    def test_default_track_keeps_default_in_name(self):
        # City of God S02E06 2026-12-17: without it the (CC) track became the default subtitle of the output
        info = {"tracks": [track(2, default=True), track(3, name="Portuguese (CC)", hi=True)]}
        self.assertEqual(webvtt_extractions(info, "ep", {"por"}), [
            (2, "ep.por.2.default.vtt"), (3, "ep.por.3.cc.vtt")])

    def test_portugal_tracks_are_skipped(self):
        info = {"tracks": [track(2, name="Portuguese (Portugal)", ietf="pt-PT"), track(3, ietf="pt-PT", name="")]}
        self.assertEqual(webvtt_extractions(info, "ep", {"por"}), [])

    def test_empty_language_list_takes_all(self):
        info = {"tracks": [track(4, lang="bul", name="Bulgarian", ietf="bg")]}
        self.assertEqual(webvtt_extractions(info, "ep", set()), [(4, "ep.bul.4.vtt")])

    def test_other_codecs_are_not_extracted(self):
        info = {"tracks": [track(2, codec_id="S_TEXT/UTF8")]}
        self.assertEqual(webvtt_extractions(info, "ep", {"por"}), [])


class ProfileLanguagesTests(unittest.TestCase):
    def test_reads_subtitle_languages(self):
        with tempfile.TemporaryDirectory() as tmp:
            ini = Path(tmp) / "p.ini"
            ini.write_text("[Subtitle]\nlanguages = por, eng\n", encoding="utf-8")
            self.assertEqual(profile_subtitle_languages(ini), {"por", "eng"})

    def test_missing_means_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            ini = Path(tmp) / "p.ini"
            ini.write_text("[Subtitle]\n", encoding="utf-8")
            self.assertEqual(profile_subtitle_languages(ini), set())


class CheckBeforeConvertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.video = self.dir / "ep.mkv"
        self.video.write_bytes(b"x")
        self.ini = self.dir / "p.ini"
        self.ini.write_text("[Subtitle]\nlanguages = por\n", encoding="utf-8")
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def _probe(self, streams, duration="2531.136"):
        return lambda path: {"format": {"duration": duration}, "streams": streams}

    def _run(self, mkvmerge_json):
        import json

        def run(cmd, **kw):
            self.calls.append(cmd)
            if "-J" in cmd:
                return subprocess.CompletedProcess(cmd, 0, json.dumps(mkvmerge_json), "")
            for spec in cmd[3:]:
                _, _, out = spec.partition(":")
                Path(out).write_text("WEBVTT\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return run

    def test_clean_file_passes(self):
        r = check_before_convert(self.video, [], self.ini, probe_fn=self._probe([{"codec_type": "subtitle",
                                 "codec_name": "subrip"}]), run=self._run({}), tools=("mkvmerge", "mkvextract"))
        self.assertIsNone(r.problem)
        self.assertEqual(r.extracted, [])
        self.assertEqual(self.calls, [])

    def test_webvtt_tracks_are_extracted(self):
        streams = [{"codec_type": "subtitle", "tags": {"language": "por"}}]
        r = check_before_convert(self.video, [], self.ini, probe_fn=self._probe(streams),
                                 run=self._run({"tracks": [track(2), track(4, lang="bul", ietf="bg")]}),
                                 tools=("mkvmerge", "mkvextract"))
        self.assertIsNone(r.problem)
        self.assertEqual([p.name for p in r.extracted], ["ep.por.2.vtt"])
        self.assertTrue((self.dir / "ep.por.2.vtt").exists())
        self.assertEqual(self.calls[1][:3], ["mkvextract", str(self.video), "tracks"])

    def test_unreadable_subtitle_without_mkvtoolnix_fails_early(self):
        streams = [{"codec_type": "subtitle", "tags": {"language": "por"}}]
        r = check_before_convert(self.video, [], self.ini, probe_fn=self._probe(streams), run=self._run({}),
                                 tools=None)
        self.assertIn("MKVToolNix", r.problem)

    def test_unreadable_subtitle_in_other_language_is_ignored(self):
        streams = [{"codec_type": "subtitle", "tags": {"language": "bul"}}]
        r = check_before_convert(self.video, [], self.ini, probe_fn=self._probe(streams), run=self._run({}),
                                 tools=None)
        self.assertIsNone(r.problem)

    def test_late_sidecar_fails_early(self):
        srt = self.dir / "ep.pt-br.srt"
        srt.write_text(SRT, encoding="utf-8")
        r = check_before_convert(self.video, [srt], self.ini, probe_fn=self._probe([], duration="2668.958"),
                                 run=self._run({}), tools=None)
        self.assertIn("46:19", r.problem)


if __name__ == "__main__":
    unittest.main()
