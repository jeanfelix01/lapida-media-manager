import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from acervo import movie_results, normalize_filters, prefilter_series, series_results  # noqa: E402

GB = 10**9
GROUPS = ["FeliX", "FLiX"]


def serie(sid, gb, path=None, title=None):
    return {"id": sid, "title": title or f"S{sid}", "year": 2020, "tvdbId": 100 + sid,
            "path": path or f"/m/Series/S{sid}", "statistics": {"sizeOnDisk": int(gb * GB)}}


def efile(fid, season, gb, name=None, group=None, cfs=(), subs=""):
    return {"id": fid, "seasonNumber": season, "path": f"/m/Series/x/{name or f'Show.S{season:02d}E{fid:02d}.mkv'}",
            "size": int(gb * GB), "releaseGroup": group, "customFormats": [{"name": c} for c in cfs],
            "mediaInfo": {"subtitles": subs}}


def f(**kw):
    return normalize_filters(kw)


class SeriesTests(unittest.TestCase):
    def test_size_range_per_title(self):
        series = [serie(1, 3), serie(2, 12), serie(3, 40)]
        files = {1: [efile(1, 1, 3)], 2: [efile(2, 1, 12)], 3: [efile(3, 1, 40)]}
        out = series_results(series, files, f(min_gb=10, max_gb=30), GROUPS)
        self.assertEqual([r["id"] for r in out], [2])

    def test_max_zero_means_no_limit(self):
        series = [serie(1, 3), serie(2, 12), serie(3, 40)]
        files = {1: [efile(1, 1, 3)], 2: [efile(2, 1, 12)], 3: [efile(3, 1, 40)]}
        out = series_results(series, files, f(min_gb=10, max_gb=0), GROUPS)
        self.assertEqual([r["id"] for r in out], [3, 2])

    def test_root_filter(self):
        series = [serie(1, 5, "/m/Anime/X"), serie(2, 5, "/m/Animes/Y"), serie(3, 5, "/m/Series/Z"),
                  serie(4, 5, "\\m\\Anime\\W")]
        self.assertEqual({s["id"] for s in prefilter_series(series, f(root="/m/Anime"))}, {1, 4})
        self.assertEqual({s["id"] for s in prefilter_series(series, f(root="/m/Anime/"))}, {1, 4})

    def test_hide_optimized_by_name_or_group(self):
        files = {1: [efile(1, 1, 2, name="X.S01E01.1080p-FeliX.mkv"), efile(2, 1, 2, group="FLiX"),
                     efile(3, 1, 2)],
                 2: [efile(4, 1, 2, name="Y.S01E01-FeliX.mkv")]}
        series = [serie(1, 6), serie(2, 2)]
        out = series_results(series, files, f(), GROUPS)
        self.assertEqual([(r["id"], r["files"]) for r in out], [(1, 1)])
        out = series_results(series, files, f(hide_optimized=False), GROUPS)
        self.assertEqual({r["id"]: r["files"] for r in out}, {1: 3, 2: 1})

    def test_size_recomputed_from_remaining_files(self):
        files = {1: [efile(1, 1, 5), efile(2, 1, 5), efile(3, 2, 5, name="Z.S02E03-FeliX.mkv")]}
        out = series_results([serie(1, 15), serie(2, 15)], files, f(min_gb=1), GROUPS)
        self.assertEqual(len(out), 1)
        r = out[0]
        self.assertEqual((r["size"], r["files"], r["gb_per_file"], r["seasons"]), (10 * GB, 2, 5.0, [1]))
        self.assertEqual(r["kind"], "series")
        self.assertEqual(r["tvdb_id"], 101)
        self.assertEqual(r["file_list"][0]["file_id"], 1)
        self.assertEqual(r["file_list"][0]["season"], 1)

    def test_range_applies_to_remaining_size(self):
        files = {1: [efile(1, 1, 5), efile(2, 1, 5, name="A-FeliX.mkv")]}
        self.assertEqual(series_results([serie(1, 10)], files, f(min_gb=8), GROUPS), [])

    def test_custom_format_filter(self):
        files = {1: [efile(1, 1, 2, cfs=("dual",)), efile(2, 1, 2, cfs=("x265",)), efile(3, 1, 2)]}
        out = series_results([serie(1, 6)], files, f(custom_format="DUAL"), GROUPS)
        self.assertEqual([x["file_id"] for x in out[0]["file_list"]], [1])

    def test_subtitle_lang_filter(self):
        files = {1: [efile(1, 1, 2, subs="English/Portuguese (Brazil)"), efile(2, 1, 2, subs="por/eng"),
                     efile(3, 1, 2, subs="English")]}
        out = series_results([serie(1, 6)], files, f(subtitle_lang="por"), GROUPS)
        self.assertEqual([x["file_id"] for x in out[0]["file_list"]], [1, 2])


class TitleSearchTests(unittest.TestCase):
    def test_title_ignores_accents_and_case(self):
        series = [serie(1, 50, title="Blue Bloods"), serie(2, 50, title="Pablo e Luisão"), serie(3, 50, title="Bluey")]
        self.assertEqual([s["id"] for s in prefilter_series(series, f(title="blue b"))], [1])
        self.assertEqual([s["id"] for s in prefilter_series(series, f(title="LUISAO"))], [2])

    def test_title_matches_alternate_titles(self):
        s = serie(1, 50, title="Shingeki no Kyojin")
        s["alternateTitles"] = [{"title": "Attack on Titan"}]
        self.assertEqual(len(prefilter_series([s], f(title="attack on"))), 1)

    def test_title_search_ignores_size_range(self):
        series = [serie(1, 2, title="Pequena")]
        files = {1: [efile(1, 1, 2)]}
        out = series_results(series, files, f(title="pequena", min_gb=10, max_gb=30), GROUPS)
        self.assertEqual([r["id"] for r in out], [1])

    def test_title_keeps_other_filters(self):
        series = [serie(1, 4, title="Show")]
        files = {1: [efile(1, 1, 2, name="Show.S01E01-FeliX.mkv"), efile(2, 1, 2)]}
        out = series_results(series, files, f(title="show"), GROUPS)
        self.assertEqual(out[0]["files"], 1)

    def test_movie_title_and_original_title(self):
        m = {"id": 1, "title": "A Viagem de Chihiro", "originalTitle": "Sen to Chihiro", "year": 2001, "tmdbId": 9,
             "path": "/m/F/x", "hasFile": True,
             "movieFile": {"id": 5, "path": "/m/F/x/x.mkv", "size": 1 * GB, "customFormats": [],
                           "mediaInfo": {"subtitles": ""}}}
        self.assertEqual(len(movie_results([m], f(catalog="radarr", title="chihiro", min_gb=10), GROUPS)), 1)
        self.assertEqual(len(movie_results([m], f(catalog="radarr", title="sen to"), GROUPS)), 1)
        self.assertEqual(movie_results([m], f(catalog="radarr", title="totoro"), GROUPS), [])


class MovieTests(unittest.TestCase):
    def movie(self, mid, gb, has=True, **kw):
        m = {"id": mid, "title": f"M{mid}", "year": 1999, "tmdbId": 600 + mid, "path": f"/m/Filmes/M{mid}",
             "hasFile": has}
        if has:
            m["movieFile"] = {"id": 50 + mid, "path": f"/m/Filmes/M{mid}/M{mid}.mkv", "size": int(gb * GB),
                              "releaseGroup": kw.get("group"), "customFormats": [], "mediaInfo": {"subtitles": ""}}
        return m

    def test_movie_results(self):
        out = movie_results([self.movie(1, 8), self.movie(2, 8, has=False), self.movie(3, 20)],
                            f(catalog="radarr", min_gb=5, max_gb=10), GROUPS)
        self.assertEqual(len(out), 1)
        r = out[0]
        self.assertEqual((r["kind"], r["id"], r["files"], r["tmdb_id"]), ("movie", 1, 1, 601))
        self.assertEqual(r["file_list"][0]["file_id"], 51)

    def test_movie_optimized_hidden(self):
        self.assertEqual(movie_results([self.movie(1, 8, group="FeliX")], f(catalog="radarr"), GROUPS), [])


class FilterTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(normalize_filters({}), {"catalog": "sonarr", "root": "", "min_gb": 0.0, "max_gb": 0.0,
                                                 "hide_optimized": True, "custom_format": "", "subtitle_lang": "",
                                                 "title": ""})

    def test_normalize_rejects_inverted_range(self):
        with self.assertRaises(ValueError):
            normalize_filters({"min_gb": 20, "max_gb": 10})

    def test_unknown_catalog_rejected(self):
        with self.assertRaises(ValueError):
            normalize_filters({"catalog": "lidarr"})


if __name__ == "__main__":
    unittest.main()
