import sys
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from apptest import webapp  # noqa: E402
except ImportError as exc:
    raise unittest.SkipTest(f"flask indisponivel: {exc}")

from queue_db import DbAutoQueue  # noqa: E402
from test_app_store import StoreAppBase  # noqa: E402

GB = 10**9
INI = """[Paths]
work_dir = C:\\work

[Behavior]
platform_target = qsv-fast
sonarr_path_root = /m
local_path_root = Y:\\N

[Automation]
enabled = true
"""

SERIES = [
    {"id": 1, "title": "Grande", "year": 2020, "tvdbId": 11, "path": "/m/Series/Grande",
     "statistics": {"sizeOnDisk": 20 * GB}},
    {"id": 2, "title": "Pequena", "year": 2021, "tvdbId": 22, "path": "/m/Series/Pequena",
     "statistics": {"sizeOnDisk": 1 * GB}},
    {"id": 3, "title": "Media", "year": 2022, "tvdbId": 33, "path": "/m/Series/Media",
     "statistics": {"sizeOnDisk": 12 * GB}},
]


def efile(fid, sid, gb):
    return {"id": fid, "seriesId": sid, "seasonNumber": 1, "path": f"/m/Series/S{sid}/S{sid}.S01E{fid:02d}.mkv",
            "size": int(gb * GB), "releaseGroup": "NTb", "customFormats": [], "mediaInfo": {}}


class AcervoBase(StoreAppBase):
    def setUp(self):
        super().setUp()
        self.ini = Path(self.tmp.name) / "config.ini"
        self.ini.write_text(INI, encoding="utf-8")
        self.queue = DbAutoQueue(self.store)
        for p in (mock.patch.object(webapp, "CONFIG_INI", self.ini), mock.patch.object(webapp, "auto_queue", self.queue)):
            p.start()
            self.patches.append(p)
        self.client = webapp.app.test_client()
        self.calls = []

    def sonarr(self, files_by_series, fail_ids=()):
        def fake(path, params=None, method="GET", body=None):
            self.calls.append((path, dict(params or {})))
            if path == "series":
                return SERIES
            if path == "episodefile":
                sid = int(params["seriesId"])
                if sid in fail_ids:
                    raise URLError("timeout")
                return files_by_series.get(sid, [])
            if path == "rootfolder":
                return [{"path": "/m/Series", "freeSpace": 5 * GB}]
            raise AssertionError(path)
        return mock.patch.object(webapp, "_auto_sonarr_request", fake)


class SearchTests(AcervoBase):
    def test_search_sonarr_fetches_files_only_for_candidates(self):
        with self.sonarr({1: [efile(1, 1, 10), efile(2, 1, 10)], 3: [efile(3, 3, 12)]}):
            resp = self.client.post("/api/acervo/search", json={"min_gb": 15, "max_gb": 30})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        data = resp.get_json()
        self.assertEqual([r["id"] for r in data["results"]], [1])
        self.assertEqual(data["count"], 1)
        self.assertAlmostEqual(data["total_gb"], 20.0)
        asked = sorted(p["seriesId"] for path, p in self.calls if path == "episodefile")
        self.assertEqual(asked, ["1"])
        self.assertEqual(data["results"][0]["file_list"][0]["local_path"],
                         webapp._map_sonarr_path("/m/Series/S1/S1.S01E01.mkv", "/m", "Y:\\N"))
        self.assertNotEqual(data["results"][0]["file_list"][0]["local_path"], "/m/Series/S1/S1.S01E01.mkv")

    def test_search_one_series_error_is_reported(self):
        with self.sonarr({1: [efile(1, 1, 20)]}, fail_ids={3}):
            resp = self.client.post("/api/acervo/search", json={"min_gb": 5})
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([r["id"] for r in data["results"]], [1])
        self.assertEqual([e["title"] for e in data["errors"]], ["Media"])

    def test_search_radarr(self):
        movies = [{"id": 7, "title": "Filme", "year": 1999, "tmdbId": 603, "path": "/m/Filmes/Filme", "hasFile": True,
                   "movieFile": {"id": 70, "path": "/m/Filmes/Filme/F.mkv", "size": 8 * GB, "releaseGroup": "X"}}]

        def fake(path, params=None, method="GET", body=None):
            self.assertEqual(path, "movie")
            return movies
        with mock.patch.object(webapp, "_auto_radarr_request", fake):
            data = self.client.post("/api/acervo/search", json={"catalog": "radarr"}).get_json()
        self.assertEqual(data["results"][0]["kind"], "movie")
        self.assertEqual(data["results"][0]["file_list"][0]["local_path"],
                         webapp._map_sonarr_path("/m/Filmes/Filme/F.mkv", "/m", "Y:\\N"))

    def test_search_arr_down_502(self):
        def down(*a, **k):
            raise URLError("refused")
        with mock.patch.object(webapp, "_auto_sonarr_request", down):
            resp = self.client.post("/api/acervo/search", json={})
        self.assertEqual(resp.status_code, 502)
        self.assertIn("Sonarr", resp.get_json()["error"])

    def test_search_bad_filters_400(self):
        resp = self.client.post("/api/acervo/search", json={"min_gb": 9, "max_gb": 2})
        self.assertEqual(resp.status_code, 400)

    def test_roots(self):
        with self.sonarr({}):
            data = self.client.get("/api/acervo/roots?catalog=sonarr").get_json()
        self.assertEqual(data["roots"], [{"path": "/m/Series", "free_gb": 5.0}])



class SearchRunTests(AcervoBase):
    """The search runs on the server and the page polls: leaving the app on the phone (which kills the
    page's open request) no longer loses the search."""

    def wait(self, run_id):
        for _ in range(300):
            state = self.client.get(f"/api/acervo/search/run/{run_id}").get_json()
            if state["status"] != "running":
                return state
            time.sleep(0.01)
        raise AssertionError("busca não terminou")

    def test_run_returns_same_result_as_direct_search(self):
        with self.sonarr({1: [efile(1, 1, 10), efile(2, 1, 10)], 3: [efile(3, 3, 12)]}):
            resp = self.client.post("/api/acervo/search/start", json={"min_gb": 15, "max_gb": 30})
            self.assertEqual(resp.status_code, 200)
            state = self.wait(resp.get_json()["id"])
        self.assertEqual(state["status"], "done")
        self.assertEqual([r["id"] for r in state["result"]["results"]], [1])

    def test_run_arr_down_is_error_state(self):
        def down(*a, **k):
            raise URLError("refused")
        with mock.patch.object(webapp, "_auto_sonarr_request", down):
            state = self.wait(self.client.post("/api/acervo/search/start", json={}).get_json()["id"])
        self.assertEqual(state["status"], "error")
        self.assertIn("Sonarr", state["error"])

    def test_run_bad_filters_400_and_unknown_404(self):
        self.assertEqual(self.client.post("/api/acervo/search/start", json={"min_gb": 9, "max_gb": 2}).status_code, 400)
        self.assertEqual(self.client.get("/api/acervo/search/run/nada").status_code, 404)

class SavedSearchTests(AcervoBase):
    def test_saved_searches_crud(self):
        a = self.client.post("/api/acervo/searches", json={"name": "Grandes", "filters": {"min_gb": 20}}).get_json()
        time.sleep(0.01)
        b = self.client.post("/api/acervo/searches", json={"name": "Anime", "filters": {"root": "/m/Anime"}}).get_json()
        listed = self.client.get("/api/acervo/searches").get_json()["searches"]
        self.assertEqual([s["id"] for s in listed], [b["id"], a["id"]])
        self.assertEqual(listed[1]["filters"]["min_gb"], 20)
        self.assertEqual(self.client.delete(f"/api/acervo/searches/{a['id']}").status_code, 200)
        self.assertEqual(len(self.client.get("/api/acervo/searches").get_json()["searches"]), 1)
        self.assertEqual(self.client.post("/api/acervo/searches", json={"name": " "}).status_code, 400)
        self.assertEqual(self.client.delete("/api/acervo/searches/nada").status_code, 404)


class AnalyzeRouteTests(AcervoBase):
    def test_analyze_route_roundtrip(self):
        from acervo_jobs import AnalysisRuns
        runs = AnalysisRuns()
        with mock.patch.object(webapp, "acervo_runs", runs), \
                mock.patch.object(webapp, "_auto_analyze", lambda p: {"recommended_mode": "audio"}):
            local = Path(self.tmp.name, "ep.mkv")
            local.write_bytes(b"x")
            resp = self.client.post("/api/acervo/analyze", json={"files": [{"file_id": 1, "local_path": str(local)}]})
            self.assertEqual(resp.status_code, 200)
            run_id = resp.get_json()["id"]
            for _ in range(200):
                state = self.client.get(f"/api/acervo/analyze/{run_id}").get_json()
                if state["status"] != "running":
                    break
                time.sleep(0.01)
            self.assertEqual(state["items"][0]["mode"], "audio")
            self.assertEqual(self.client.get("/api/acervo/analyze/nada").status_code, 404)
            self.assertEqual(self.client.post(f"/api/acervo/analyze/{run_id}/cancel").status_code, 200)
            self.assertEqual(self.client.post("/api/acervo/analyze", json={"files": []}).status_code, 400)

    def test_remote_for_uses_rclone_config(self):
        self.ini.write_text(INI + "rclone_remote = netfelix:\nrclone_local_root = Y:\\N\n", encoding="utf-8")
        self.assertEqual(webapp._acervo_remote_for("Y:\\N\\Series\\a.mkv"), "netfelix:Series/a.mkv")
        self.assertIsNone(webapp._acervo_remote_for("Z:\\x.mkv"))


class EnqueueTests(AcervoBase):
    def ep(self, fid=1, episode=None, mode="audio", **kw):
        d = {"kind": "episode", "series_id": 7, "tvdb_id": 11, "title": "Andor", "year": 2022, "season": 2,
             "file_id": fid, "path": f"/m/Series/Andor/S02E0{fid}.mkv",
             "local_path": webapp._map_sonarr_path(f"/m/Series/Andor/S02E0{fid}.mkv", "/m", "Y:\\N"),
             "release_group": "NTb", "mode": mode}
        if episode is not None:
            d["episode"] = episode
        d.update(kw)
        return d

    def movie(self, mode="video"):
        return {"kind": "movie", "movie_id": 603, "tmdb_id": 603, "title": "The Matrix", "year": 1999, "file_id": 5,
                "path": "/m/Filmes/M.mkv", "local_path": webapp._map_sonarr_path("/m/Filmes/M.mkv", "/m", "Y:\\N"), "release_group": "C76",
                "mode": mode}

    def test_enqueue_builds_items(self):
        before = time.time()
        resp = self.client.post("/api/acervo/enqueue", json={
            "items": [self.ep(1, episode=1), self.movie(), self.ep(2, episode=2, mode="skip"), self.ep(3, episode=3, mode="")],
            "ignore_window": True})
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertEqual(resp.get_json(), {"added": 2, "skipped_existing": 0, "unresolved": []})
        items = {i.get("kind") or "episode": i for i in self.queue.all()}
        ep, mv = items["episode"], items["movie"]
        self.assertEqual((ep["status"], ep["source"], ep["forced_mode"], ep["ignore_window"]),
                         ("pending", "acervo", "audio", True))
        self.assertEqual((ep["series_id"], ep["season"], ep["episode"], ep["episode_file_id"], ep["sonarr_path"]),
                         (7, 2, 1, 1, "/m/Series/Andor/S02E01.mkv"))
        self.assertEqual(ep["local_path"], webapp._map_sonarr_path("/m/Series/Andor/S02E01.mkv", "/m", "Y:\\N"))
        self.assertLessEqual(ep["available_at"], time.time())
        self.assertGreaterEqual(ep["created_at"], before)
        self.assertEqual((mv["movie_id"], mv["tmdb_id"], mv["forced_mode"], mv["movie_file_id"]), (603, 603, "video", 5))

    def test_enqueue_keeps_analysed_size(self):
        # the worker drops forced_mode when the file no longer has this size (review #1)
        self.client.post("/api/acervo/enqueue", json={"items": [self.ep(1, episode=1, size=7_000_000_000)]})
        self.assertEqual(self.queue.all()[0]["forced_size"], 7_000_000_000)

    def test_enqueue_accepts_combined_modes(self):
        self.client.post("/api/acervo/enqueue", json={"items": [
            self.ep(1, episode=1, mode="legendas+video"), self.ep(2, episode=2, mode="audio+legendas-anime"),
            self.ep(3, episode=3, mode="video+x")]})
        modes = sorted(i["forced_mode"] for i in self.queue.all())
        self.assertEqual(modes, ["audio+legendas-anime", "video+legendas"])

    def test_ignore_window_defaults_false(self):
        self.client.post("/api/acervo/enqueue", json={"items": [self.ep(1, episode=1)]})
        self.assertIs(self.queue.all()[0]["ignore_window"], False)

    def test_enqueue_existing_pending_not_duplicated(self):
        self.client.post("/api/acervo/enqueue", json={"items": [self.ep(1, episode=1)]})
        resp = self.client.post("/api/acervo/enqueue", json={"items": [self.ep(1, episode=1, mode="video")]})
        self.assertEqual(resp.get_json(), {"added": 0, "skipped_existing": 1, "unresolved": []})
        self.assertEqual(len(self.queue.all()), 1)

    def test_enqueue_fills_episode_number_from_sonarr(self):
        calls = []

        def fake(path, params=None, method="GET", body=None):
            calls.append((path, params))
            return [{"id": 1, "episodeFileId": 2, "seasonNumber": 2, "episodeNumber": 6},
                    {"id": 2, "episodeFileId": 1, "seasonNumber": 2, "episodeNumber": 5},
                    {"id": 3, "episodeFileId": 1, "seasonNumber": 2, "episodeNumber": 4}]
        with mock.patch.object(webapp, "_auto_sonarr_request", fake):
            resp = self.client.post("/api/acervo/enqueue", json={"items": [self.ep(1), self.ep(2)]})
        self.assertEqual(resp.get_json()["added"], 2)
        got = sorted((i["episode_file_id"], i["episode"]) for i in self.queue.all())
        self.assertEqual(got, [(1, 4), (2, 6)])
        self.assertEqual(calls, [("episode", {"seriesId": "7"})])

    def test_enqueue_recomputes_local_path(self):
        # a stale tab or another LAN client cannot point the conversion (and the deletion) at another file
        self.client.post("/api/acervo/enqueue", json={"items": [self.ep(1, episode=1, local_path="C:\\Windows\\x.mkv")]})
        self.assertEqual(self.queue.all()[0]["local_path"],
                         webapp._map_sonarr_path("/m/Series/Andor/S02E01.mkv", "/m", "Y:\\N"))

    def test_enqueue_ignore_window_string_false(self):
        self.client.post("/api/acervo/enqueue", json={"items": [self.ep(1, episode=1)], "ignore_window": "false"})
        self.assertIs(self.queue.all()[0]["ignore_window"], False)

    def test_enqueue_unresolved_episode_not_queued(self):
        def fake(path, params=None, method="GET", body=None):
            return [{"id": 1, "episodeFileId": 2, "seasonNumber": 2, "episodeNumber": 6}]
        with mock.patch.object(webapp, "_auto_sonarr_request", fake):
            resp = self.client.post("/api/acervo/enqueue", json={"items": [self.ep(1), self.ep(2)]})
        body = resp.get_json()
        self.assertEqual(body["added"], 1)
        self.assertEqual([u["path"] for u in body["unresolved"]], ["/m/Series/Andor/S02E01.mkv"])
        self.assertEqual([(i["episode_file_id"], i["episode"]) for i in self.queue.all()], [(2, 6)])

    def test_enqueue_file_id_string(self):
        def fake(path, params=None, method="GET", body=None):
            return [{"id": 1, "episodeFileId": 11, "seasonNumber": 2, "episodeNumber": 3}]
        with mock.patch.object(webapp, "_auto_sonarr_request", fake):
            self.client.post("/api/acervo/enqueue", json={"items": [self.ep("11")]})
        self.assertEqual([(i["episode_file_id"], i["episode"]) for i in self.queue.all()], [(11, 3)])

    def test_enqueue_empty_400(self):
        self.assertEqual(self.client.post("/api/acervo/enqueue", json={"items": []}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
