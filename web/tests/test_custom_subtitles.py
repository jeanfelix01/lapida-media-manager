import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace as N

CUSTOM = Path(__file__).resolve().parents[2] / "sickbeard" / "sma-overlay" / "config" / "custom.py"
spec = importlib.util.spec_from_file_location("sma_custom", CUSTOM)
custom = importlib.util.module_from_spec(spec)
spec.loader.exec_module(custom)


class _Log:
    def info(self, *_):
        pass


MP = N(log=_Log())


def sub(i, lang="por", title=None, codec="ass", **disp):
    md = {"language": lang}
    if title:
        md["title"] = title
    return N(index=i, type="subtitle", metadata=md, disposition=disp, codec=codec)


def kept(subs):
    info = N(subtitle=subs, audio=[])
    return [s.index for s in subs if not custom.skipStream(MP, s, info, "x", None)]


class CustomSubtitleTests(unittest.TestCase):
    def test_only_sdh_is_kept_as_fallback(self):
        self.assertEqual(kept([sub(3, title="Brazilian (SDH)", hearing_impaired=True)]), [3])

    def test_sdh_dropped_when_regular_exists(self):
        self.assertEqual(kept([sub(3, forced=True), sub(4), sub(5, hearing_impaired=True)]), [3, 4])

    def test_sdh_fallback_with_forced(self):
        self.assertEqual(kept([sub(3, title="Brazilian (Forced)", forced=True), sub(4, title="Brazilian [CC]")]), [3, 4])

    def test_portugal_sdh_not_used_as_fallback(self):
        self.assertEqual(kept([sub(3, title="Portuguese (Portugal) SDH", hearing_impaired=True)]), [])

    def test_only_one_sdh_fallback(self):
        self.assertEqual(kept([sub(3, title="SDH", hearing_impaired=True), sub(4, title="Brazilian SDH")]), [4])

    def test_unreadable_codec_dropped_in_any_language(self):
        # BiOMA WEB-DL: "[CC]" tracks ffprobe reports as codec "unknown" made ffmpeg fail (dvdsub)
        subs = [sub(3, title="Portuguese (Brazil) [Forced]"), sub(4, title="Portuguese (Brazil)"),
                sub(5, title="Portuguese (Brazil) [CC]", codec="unknown"), sub(6, "eng", "English (United States)"),
                sub(7, "eng", "English (United States) [CC]", codec="unknown"), sub(8, "eng", codec="none")]
        self.assertEqual(kept(subs), [3, 4, 6])

    def test_unreadable_pt_is_not_the_kept_full(self):
        self.assertEqual(kept([sub(3, codec="unknown"), sub(4, title="Portuguese")]), [4])


def audio(i, lang):
    return N(index=i, type="audio", metadata={"language": lang}, disposition={}, codec="aac")


def kept_audio(langs, original, allowed=("por", "eng")):
    """Languages kept by the hook plus SMA's own rule: allowed list with the original language added."""
    tracks = [audio(i, lang) for i, lang in enumerate(langs, 1)]
    awl = list(allowed)
    if awl and original and original not in awl:
        awl.append(original)
    mp = N(log=_Log(), settings=N(awl=awl))
    info = N(subtitle=[], audio=tracks)
    tagdata = N(original_language=original) if original else None
    return [a.metadata["language"] for a in tracks
            if not custom.skipStream(mp, a, info, "x", tagdata) and (not awl or a.metadata["language"] in awl)]


class CustomAudioLanguageTests(unittest.TestCase):
    """Issue #24: the language TMDB calls original may not be the one in the file."""

    def test_track_kept_when_the_original_language_is_not_in_the_file(self):
        self.assertEqual(kept_audio(["por", "spa"], "fra"), ["por", "spa"])
        self.assertEqual(kept_audio(["por", "eng", "spa"], "fra"), ["por", "eng", "spa"])

    def test_tracks_kept_when_the_original_language_is_unknown(self):
        self.assertEqual(kept_audio(["por", "spa"], None), ["por", "spa"])

    def test_never_leaves_only_portuguese(self):
        self.assertEqual(kept_audio(["por", "spa"], "por"), ["por", "spa"])
        self.assertEqual(kept_audio(["por", "spa", "fra"], "por"), ["por", "spa", "fra"])

    def test_dubs_still_dropped_when_the_original_is_in_the_file(self):
        self.assertEqual(kept_audio(["por", "eng", "spa", "fra"], "eng"), ["por", "eng"])
        self.assertEqual(kept_audio(["por", "jpn", "spa"], "jpn"), ["por", "jpn"])

    def test_copy_modes_keep_every_track(self):
        self.assertEqual(kept_audio(["por", "spa", "fra"], "ita", allowed=()), ["por", "spa", "fra"])


if __name__ == "__main__":
    unittest.main()
