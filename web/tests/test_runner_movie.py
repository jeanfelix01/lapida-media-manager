import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

import run_sma_series as runner  # noqa: E402

AUDIO_DUAL = [{"codec": "aac", "channels": 2, "language": "por"}, {"codec": "aac", "channels": 2, "language": "eng"}]
RESULT = {"x": 1920, "y": 800, "options": {"video": {"codec": "h264"}, "audio": AUDIO_DUAL}}


class MovieNameTests(unittest.TestCase):
    def test_movie_name(self):
        m = runner.MovieMeta(title="Coyote vs. Acme", year="2026", tmdbid="1")
        self.assertEqual(
            runner.build_movie_release_name(Path("Coyote.vs.Acme.(2026).WEBDL-1080p.DUAL-BiOMA.mkv"), RESULT, m, tag="-FeliX"),
            "Coyote.vs.Acme.(2026).1080p.WEB-DL.AAC2.0.H.264.DUAL-FeliX.mkv")

    def test_movie_name_accents_single_audio(self):
        r = dict(RESULT, options={"video": {"codec": "h264"}, "audio": [AUDIO_DUAL[0]]})
        name = runner.build_movie_release_name(Path("x.mkv"), r, runner.MovieMeta(title="Amélie", year="2001"), tag="FeliX")
        self.assertEqual(name, "Amelie.(2001).1080p.WEB-DL.AAC2.0.H.264-FeliX.mkv")

    def test_movie_name_without_tag(self):
        m = runner.MovieMeta(title="Coyote vs. Acme", year="2026", tmdbid="1")
        self.assertEqual(runner.build_movie_release_name(Path("a.mkv"), RESULT, m),
                         "Coyote.vs.Acme.(2026).1080p.WEB-DL.AAC2.0.H.264.DUAL.mkv")

    def test_release_tag_normalized(self):
        self.assertEqual([runner.release_tag(t) for t in ("", "  ", "Tag", "-Tag", " --Tag ")], ["", "", "-Tag", "-Tag", "-Tag"])

    def test_meta_from_folder(self):
        self.assertEqual(
            runner.movie_meta_from_folder(Path("/m/Filmes/A/Avatar (2009)/Avatar.(2009).WEBDL-1080p-C76.mkv")),
            runner.MovieMeta(title="Avatar", year="2009"))
        self.assertIsNone(runner.movie_meta_from_folder(Path("/m/semano/x.mkv")))


class MovieAlreadyConvertedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name) / "Avatar (2009)"
        self.folder.mkdir()
        self.orig = self.folder / "Avatar.(2009).WEBDL-1080p.DUAL-C76.mkv"
        self.orig.write_bytes(b"x")
        self.movie = runner.MovieMeta("Avatar", "2009")

    def tearDown(self):
        self.tmp.cleanup()

    def test_converted_movie_in_folder(self):
        (self.folder / "Avatar.(2009).1080p.WEB-DL.AAC2.0.H.264.DUAL-FeliX.mkv").write_bytes(b"x")
        self.assertTrue(runner.already_converted(self.orig, self.folder, "-FeliX", movie=self.movie))

    def test_not_converted(self):
        self.assertFalse(runner.already_converted(self.orig, self.folder, "-FeliX", movie=self.movie))

    def test_other_movie_converted_does_not_count(self):
        (self.folder / "Avatar.2.(2022).1080p.WEB-DL.AAC2.0.H.264-FeliX.mkv").write_bytes(b"x")
        self.assertFalse(runner.already_converted(self.orig, self.folder, "-FeliX", movie=self.movie))


class SmaIdArgsTests(unittest.TestCase):
    def test_movie_uses_tmdb(self):
        self.assertEqual(runner.sma_id_args("123", runner.MovieMeta("The Matrix", "1999", "603")), ["-tmdb", "603"])

    def test_episode_uses_tvdb(self):
        self.assertEqual(runner.sma_id_args("123", None), ["-tvdb", "123"])
        self.assertEqual(runner.sma_id_args(None, None), [])


class MovieEventTests(unittest.TestCase):
    def test_event_has_movie_fields(self):
        import io
        import json
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            runner.emit_series_event(Path("/x/Avatar.(2009).WEBDL-1080p-C76.mkv"), None, None, None,
                                     movie=runner.MovieMeta("Avatar", "2009", "19995"))
        payload = json.loads(out.getvalue().strip().removeprefix("MM_SERIES_EVENT "))
        self.assertEqual((payload["kind"], payload["title"], payload["year"], payload["tmdb_id"]),
                         ("movie", "Avatar", "2009", "19995"))
        self.assertEqual((payload["season"], payload["episode"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
