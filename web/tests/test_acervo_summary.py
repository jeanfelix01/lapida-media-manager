import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from acervo import analysis_summary  # noqa: E402


def result(video=None, audio=None, subtitle=None, mode="full"):
    return {
        "recommended_mode": mode,
        "video": {"codec": "hevc", "width": 1920, "height": 1080, "bitrate": 4100, "ok": False,
                  "reason": "codec hevc não é target", **(video or {})},
        "audio": {"streams": [{"codec": "eac3", "language": "eng", "channels": 6},
                              {"codec": "aac", "language": "por", "channels": 2}], "ok": False, **(audio or {})},
        "subtitle": {"streams": [{}] * 6, "external": [], "ok": False, "removed": 4, "internal_pt": True,
                     **(subtitle or {})},
    }


class AnalysisSummaryTests(unittest.TestCase):
    def test_video_specs_and_action(self):
        v = analysis_summary(result())["video"]
        self.assertEqual(v["info"], "hevc 1080p · 4.1 Mbps")
        self.assertEqual((v["action"], v["work"]), ("converter para H.264", True))
        v = analysis_summary(result(video={"crf": 26}))["video"]
        self.assertEqual(v["action"], "converter para H.264 em CRF 26")
        v = analysis_summary(result(video={"codec": "h264", "width": 1280, "height": 720, "bitrate": 1800,
                                           "ok": True, "reason": "compatível"}))["video"]
        self.assertEqual((v["info"], v["action"], v["work"]), ("h264 720p · 1.8 Mbps", "copiar", False))

    def test_video_action_says_what_changes(self):
        def acao(reason):
            return analysis_summary(result(video={"codec": "h264", "reason": reason}))["video"]["action"]
        self.assertEqual(acao("bitrate 7800 kbps acima do limite 2500"), "reconverter (passou de 2500 kbps)")
        self.assertEqual(acao("largura 3840 acima do limite 1920"), "reduzir resolução (limite 1920 px)")
        self.assertEqual(acao("ffprobe falhou: x"), "converter")
        self.assertEqual(acao(None), "converter")

    def test_bitrate_action_shows_quality_not_a_cap(self):
        # max-bitrate only decides whether to re-encode; QSV encodes by quality (crf -> global_quality)
        v = analysis_summary(result(video={"codec": "h264", "crf": 26,
                                           "reason": "bitrate 4900 kbps acima do limite 2500"}))["video"]
        self.assertEqual(v["action"], "reconverter em CRF 26 (passou de 2500 kbps)")

    def test_wide_1080p_and_unknown_values(self):
        v = analysis_summary(result(video={"width": 1920, "height": 800, "bitrate": None}))["video"]
        self.assertEqual(v["info"], "hevc 1080p")
        v = analysis_summary(result(video={"codec": None, "width": None, "height": None, "bitrate": None}))["video"]
        self.assertEqual(v["info"], "?")

    def test_audio_tracks(self):
        a = analysis_summary(result())["audio"]
        self.assertEqual((a["info"], a["action"], a["work"]), ("eng EAC3 5.1 · por AAC 2.0", "converter para AAC", True))
        a = analysis_summary(result(audio={"ok": True}))["audio"]
        self.assertEqual((a["action"], a["work"]), ("copiar", False))

    def test_audio_many_tracks_are_shortened(self):
        tracks = [{"codec": "ac3", "language": lang, "channels": 2} for lang in ("eng", "por", "spa", "fra", "ita")]
        self.assertEqual(analysis_summary(result(audio={"streams": tracks}))["audio"]["info"],
                         "eng AC3 2.0 · por AC3 2.0 · spa AC3 2.0 · +2")

    def test_subtitle_says_only_what_will_be_done(self):
        def acao(**sub):
            s = analysis_summary(result(subtitle=sub))["legendas"]
            return s["action"], s["work"]
        self.assertEqual(acao(), ("remover 4 de 6 faixas", True))
        self.assertEqual(acao(ok=True, removed=0), ("nada a fazer", False))
        self.assertEqual(acao(internal_pt=False, removed=0, streams=[]), ("sem legenda pt-BR", True))
        self.assertEqual(acao(internal_pt=False, removed=2, streams=[{}, {}]), ("sem legenda pt-BR · remover 2 de 2", True))
        self.assertEqual(acao(internal_pt=False, removed=0, external=["x.pt.srt"]), ("embutir legenda externa", True))

    def test_old_analysis_without_counts(self):
        s = analysis_summary(result(subtitle={"removed": None, "internal_pt": None, "ok": False,
                                              "reason": "legendas sobrando"}))["legendas"]
        self.assertEqual((s["action"], s["work"]), ("legendas sobrando", True))

    def test_not_a_dict_parts(self):
        self.assertEqual(analysis_summary({"recommended_mode": "full"})["video"]["info"], "?")


if __name__ == "__main__":
    unittest.main()
