import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arr_unmonitor import unmonitor_episode, unmonitor_movie  # noqa: E402

NEW = "Show.S01E01.Pilot.1080p.WEB-DL.AAC2.0.H.264.DUAL-FeliX.mkv"
NEW_ENG = "Show.S01E01.Pilot.1080p.WEB-DL.AAC2.0.H.264-FeliX.mkv"


class FakeArr:
    def __init__(self, routes):
        self.routes = routes
        self.puts = []

    def __call__(self, path, params=None, method="GET", body=None):
        if method == "PUT":
            self.puts.append((path, body))
            return body
        key = path if not params else f"{path}?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        return self.routes[key]


def series_routes(file_names, ep_file_ids=(101, 102)):
    past = "2020-01-01T00:00:00Z"
    episodes = [
        {"id": 11, "seasonNumber": 1, "episodeNumber": 1, "episodeFileId": ep_file_ids[0], "hasFile": bool(ep_file_ids[0]), "airDateUtc": past},
        {"id": 12, "seasonNumber": 1, "episodeNumber": 2, "episodeFileId": ep_file_ids[1], "hasFile": bool(ep_file_ids[1]), "airDateUtc": past},
        {"id": 21, "seasonNumber": 2, "episodeNumber": 1, "episodeFileId": 0, "hasFile": False},
    ]
    files = [{"id": 100 + i + 1, "seasonNumber": 1, "path": f"/tv/Show/Season 01/{n}"} for i, n in enumerate(file_names)]
    routes = {
        "episode?seriesId=5": episodes,
        "episodefile?seriesId=5": files,
        "series/5": {"id": 5, "seasons": [{"seasonNumber": 1, "monitored": True}, {"seasonNumber": 2, "monitored": True}]},
    }
    for f in files:
        routes[f"episodefile/{f['id']}"] = f
    return routes


class EpisodeTests(unittest.TestCase):
    def test_episode_waits_when_file_is_old(self):
        arr = FakeArr(series_routes(["Show.S01E01.WEB-DL.mkv", "Show.S01E02-FeliX.mkv"]))
        self.assertEqual(unmonitor_episode(arr, 5, 1, 1, NEW), "wait")
        self.assertEqual(arr.puts, [])

    def test_episode_waits_without_file(self):
        arr = FakeArr(series_routes(["x.mkv", "y.mkv"], ep_file_ids=(0, 102)))
        self.assertEqual(unmonitor_episode(arr, 5, 1, 1, NEW), "wait")
        self.assertEqual(arr.puts, [])

    def test_episode_done_unmonitors_episode(self):
        arr = FakeArr(series_routes([NEW, "Show.S01E02.WEB-DL.mkv"]))
        self.assertEqual(unmonitor_episode(arr, 5, 1, 1, NEW), "done")
        self.assertEqual(arr.puts, [("episode/monitor", {"episodeIds": [11], "monitored": False})])

    def test_name_compare_ignores_case(self):
        arr = FakeArr(series_routes([NEW.lower(), "Show.S01E02.WEB-DL.mkv"]))
        self.assertEqual(unmonitor_episode(arr, 5, 1, 1, NEW), "done")

    def test_season_unmonitored_when_all_felix(self):
        arr = FakeArr(series_routes([NEW, "Show.S01E02.Two.1080p.DUAL-FeliX.mkv"]))
        self.assertEqual(unmonitor_episode(arr, 5, 1, 1, NEW), "done")
        self.assertEqual(len(arr.puts), 2)
        path, body = arr.puts[1]
        self.assertEqual(path, "series/5")
        seasons = {s["seasonNumber"]: s["monitored"] for s in body["seasons"]}
        self.assertEqual(seasons, {1: False, 2: True})

    def test_season_kept_when_one_not_felix(self):
        arr = FakeArr(series_routes([NEW, "Show.S01E02.WEB-DL.mkv"]))
        unmonitor_episode(arr, 5, 1, 1, NEW)
        self.assertNotIn("series/5", [p for p, _ in arr.puts])

    def _with_extra_episode(self, extra):
        routes = series_routes([NEW, "Show.S01E02.Two.1080p.DUAL-FeliX.mkv"])
        routes["episode?seriesId=5"] = routes["episode?seriesId=5"] + [dict(
            {"id": 13, "seasonNumber": 1, "episodeNumber": 3, "episodeFileId": 0, "hasFile": False}, **extra)]
        return FakeArr(routes)

    def test_season_kept_when_episode_missing(self):
        """Unmonitoring the season would stop Sonarr from grabbing the missing episode."""
        arr = self._with_extra_episode({"airDateUtc": "2020-01-08T00:00:00Z"})
        self.assertEqual(unmonitor_episode(arr, 5, 1, 1, NEW), "done")
        self.assertNotIn("series/5", [p for p, _ in arr.puts])

    def test_season_kept_when_episode_unaired(self):
        arr = self._with_extra_episode({"airDateUtc": "2999-01-01T00:00:00Z"})
        unmonitor_episode(arr, 5, 1, 1, NEW)
        self.assertNotIn("series/5", [p for p, _ in arr.puts])

    def test_episode_without_dual_stays_monitored(self):
        arr = FakeArr(series_routes([NEW_ENG, "Show.S01E02.Two.1080p.DUAL-FeliX.mkv"]))
        self.assertEqual(unmonitor_episode(arr, 5, 1, 1, NEW_ENG), "not_dual")
        self.assertEqual(arr.puts, [])

    def test_season_kept_when_one_episode_not_dual(self):
        arr = FakeArr(series_routes([NEW, "Show.S01E02.Two.1080p-FeliX.mkv"]))
        self.assertEqual(unmonitor_episode(arr, 5, 1, 1, NEW), "done")
        self.assertNotIn("series/5", [p for p, _ in arr.puts])

    def test_unknown_episode_waits(self):
        arr = FakeArr(series_routes([NEW, "y.mkv"]))
        self.assertEqual(unmonitor_episode(arr, 5, 3, 9, NEW), "wait")


class MovieTests(unittest.TestCase):
    def routes(self, name):
        return {"movie/7": {"id": 7, "movieFile": {"path": f"/movies/Filme (2020)/{name}", "relativePath": name}}}

    def test_movie_done(self):
        name = "Filme.(2020).1080p.WEB-DL.AAC2.0.H.264.DUAL-FeliX.mkv"
        arr = FakeArr(self.routes(name))
        self.assertEqual(unmonitor_movie(arr, 7, name), "done")
        self.assertEqual(arr.puts, [("movie/editor", {"movieIds": [7], "monitored": False})])

    def test_movie_without_portuguese_dual_stays_monitored(self):
        """Only DUAL is final: an English-only file must keep Radarr hunting the DUAL release."""
        name = "Filme.(2020).1080p.WEB-DL.AAC2.0.H.264-FeliX.mkv"
        arr = FakeArr(self.routes(name))
        self.assertEqual(unmonitor_movie(arr, 7, name), "not_dual")
        self.assertEqual(arr.puts, [])

    def test_movie_with_tag_requires_it(self):
        name = "Filme.(2020).1080p.WEB-DL.AAC2.0.H.264.DUAL-Outro.mkv"
        self.assertEqual(unmonitor_movie(FakeArr(self.routes(name)), 7, name, tag="-FeliX"), "not_dual")
        self.assertEqual(unmonitor_movie(FakeArr(self.routes(name)), 7, name), "done")  # no tag: DUAL is enough
        tagged = "Filme.(2020).1080p.WEB-DL.AAC2.0.H.264.DUAL-FeliX.mkv"
        self.assertEqual(unmonitor_movie(FakeArr(self.routes(tagged)), 7, tagged, tag="-FeliX"), "done")

    def test_movie_waits_on_old_file(self):
        arr = FakeArr(self.routes("Filme.2020.WEB-DL.mkv"))
        self.assertEqual(unmonitor_movie(arr, 7, "Filme.(2020).1080p-FeliX.mkv"), "wait")
        self.assertEqual(arr.puts, [])

    def test_movie_without_file_waits(self):
        arr = FakeArr({"movie/7": {"id": 7}})
        self.assertEqual(unmonitor_movie(arr, 7, "x-FeliX.mkv"), "wait")


if __name__ == "__main__":
    unittest.main()
