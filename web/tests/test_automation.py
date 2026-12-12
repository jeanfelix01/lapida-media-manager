import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from automation import (  # noqa: E402
    AutoQueue,
    episode_is_playing,
    in_window,
    is_optimized_release,
    items_from_webhook,
)
import automation  # noqa: E402


def _item(series_id=7, season=2, episode=1, path="Y:/S/Andor/S02E01-NTb.mkv", **kw):
    base = {
        "series_id": series_id, "tvdb_id": 1, "series_title": "Andor", "season": season,
        "episode": episode, "episode_file_id": 1, "sonarr_path": path, "local_path": path,
        "release_group": None, "available_at": 0, "created_at": 0,
    }
    base.update(kw)
    return base


class SkipGroupTests(unittest.TestCase):
    def test_skip_groups(self):
        g = ["FeliX", "FLiX"]
        self.assertTrue(is_optimized_release("/x/Show.S01E01.1080p-FLiX.mkv", None, g))
        self.assertTrue(is_optimized_release("/x/Show.S01E01.1080p.WEB-DL-felix.mkv", None, g))
        self.assertTrue(is_optimized_release("/x/Show.S01E01.mkv", "FLiX", g))
        self.assertFalse(is_optimized_release("/x/Show.S01E01.1080p-NTb.mkv", "NTb", g))
        self.assertFalse(is_optimized_release("/x/FLiXers.S01E01-NTb.mkv", None, g))

    def test_windows_path(self):
        self.assertTrue(is_optimized_release(r"Y:\S\Show.S01E01-FeliX.mkv", "", ["FeliX"]))


class WebhookTests(unittest.TestCase):
    def test_webhook_test_event_ignored(self):
        self.assertEqual(items_from_webhook({"eventType": "Test"}, str, 0, 15), [])

    def test_webhook_without_file_ignored(self):
        self.assertEqual(items_from_webhook({"eventType": "Download", "series": {"id": 1}}, str, 0, 15), [])

    def test_webhook_download(self):
        p = {"eventType": "Download", "series": {"id": 7, "title": "Andor", "tvdbId": 393189},
             "episodes": [{"seasonNumber": 2, "episodeNumber": 1}, {"seasonNumber": 2, "episodeNumber": 2}],
             "episodeFile": {"id": 99, "path": "/m/Series/Andor/S02E01-NTb.mkv", "releaseGroup": "NTb"}}
        items = items_from_webhook(p, lambda s: s.replace("/m", "Y:"), 1000, 15)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual((it["local_path"], it["available_at"], it["season"], it["episode"]),
                         ("Y:/Series/Andor/S02E01-NTb.mkv", 1000 + 900, 2, 1))
        self.assertEqual((it["status"], it["attempts"], it["series_id"], it["tvdb_id"], it["release_group"]),
                         ("pending", 0, 7, 393189, "NTb"))
        self.assertTrue(it["id"])


class QueueTests(unittest.TestCase):
    def make_queue(self, path):
        return AutoQueue(path)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "q.json"
        self.q = self.make_queue(self.path)
        self.q.load()

    def tearDown(self):
        self.tmp.cleanup()

    def test_same_path_not_duplicated(self):
        self.assertEqual(self.q.add([_item()]), 1)
        self.assertEqual(self.q.add([_item()]), 0)
        self.assertEqual(len(self.q.by_status("pending")), 1)

    def test_upgrade_replaces_pending_same_episode(self):
        self.q.add([_item(path="Y:/a.mkv")])
        self.q.add([_item(path="Y:/b.mkv")])
        pending = self.q.by_status("pending")
        self.assertEqual([p["local_path"] for p in pending], ["Y:/b.mkv"])

    def test_acervo_item_never_replaces_pending_import(self):
        # Review #2: the Acervo may hold a stale path; the webhook/history item is newer.
        self.q.add([_item(path="Y:/new.mkv")])
        self.assertEqual(self.q.add([_item(path="Y:/old.mkv", source="acervo", forced_mode="audio")]), 0)
        self.assertEqual([p["local_path"] for p in self.q.by_status("pending")], ["Y:/new.mkv"])

    def test_import_still_replaces_pending_acervo_item(self):
        self.q.add([_item(path="Y:/old.mkv", source="acervo", forced_mode="audio")])
        self.assertEqual(self.q.add([_item(path="Y:/new.mkv")]), 1)
        self.assertEqual([p["local_path"] for p in self.q.by_status("pending")], ["Y:/new.mkv"])

    def test_done_does_not_block_new_path(self):
        self.q.add([_item(path="Y:/a.mkv")])
        first = self.q.by_status("pending")[0]
        self.q.update(first["id"], status="done")
        self.assertEqual(self.q.add([_item(path="Y:/b.mkv")]), 1)
        self.assertEqual(len(self.q.by_status("pending")), 1)
        self.assertEqual(len(self.q.by_status("done")), 1)

    def test_recover_converting(self):
        self.q.add([_item()])
        it = self.q.by_status("pending")[0]
        self.q.update(it["id"], status="converting", job_id="j1")
        q2 = self.make_queue(self.path)
        q2.load()
        q2.recover_after_restart()
        self.assertEqual(q2.get(it["id"])["status"], "pending")
        q3 = self.make_queue(self.path)
        q3.load()
        self.assertEqual(q3.get(it["id"])["status"], "pending")

    def test_persisted_json(self):
        self.q.add([_item()])
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["items"]), 1)

    def test_next_ready_respects_available_at(self):
        self.q.add([_item(path="Y:/late.mkv", episode=2, available_at=500, created_at=2)])
        self.q.add([_item(path="Y:/early.mkv", episode=1, available_at=100, created_at=1)])
        self.assertIsNone(self.q.next_ready(50))
        self.assertEqual(self.q.next_ready(200)["local_path"], "Y:/early.mkv")
        self.assertEqual(self.q.next_ready(600)["local_path"], "Y:/early.mkv")

    def test_remove(self):
        self.q.add([_item()])
        it = self.q.by_status("pending")[0]
        self.q.remove(it["id"])
        self.assertIsNone(self.q.get(it["id"]))


class WindowAndPlexTests(unittest.TestCase):
    def test_window(self):
        self.assertTrue(in_window(datetime(2026, 1, 1, 1, 0), "22:00", "06:00"))
        self.assertFalse(in_window(datetime(2026, 1, 1, 12, 0), "22:00", "06:00"))
        self.assertTrue(in_window(datetime(2026, 1, 1, 12, 0), "00:00", "23:59"))
        self.assertTrue(in_window(datetime(2026, 1, 1, 12, 0), "", ""))

    def test_playing_match(self):
        s = [{"grandparentTitle": "Andor", "parentIndex": 2, "index": 1, "file": None}]
        self.assertTrue(episode_is_playing(s, "andor", 2, 1, None))
        self.assertFalse(episode_is_playing(s, "Andor", 2, 2, None))
        self.assertTrue(episode_is_playing(
            [{"grandparentTitle": "X", "parentIndex": 0, "index": 0, "file": "Y:/a/b.mkv"}],
            "Andor", 2, 1, "y:\\a\\b.mkv"))


RADARR_PAYLOAD = {
    "eventType": "Download", "isUpgrade": False,
    "movie": {"id": 42, "title": "Coyote vs. Acme", "year": 2026, "tmdbId": 1001, "imdbId": "tt1",
              "folderPath": "/m/Filmes/C/Coyote vs. Acme (2026)"},
    "movieFile": {"id": 9, "relativePath": "Coyote.vs.Acme.(2026).WEBDL-1080p.DUAL-BiOMA.mkv",
                  "path": "/m/Filmes/C/Coyote vs. Acme (2026)/Coyote.vs.Acme.(2026).WEBDL-1080p.DUAL-BiOMA.mkv",
                  "releaseGroup": "BiOMA"},
}


def _movie(movie_id=42, path="Y:/F/m.mkv", **kw):
    it = automation.new_movie_item(movie_id=movie_id, tmdb_id=1, imdb_id=None, title="Avatar", year=2009,
                                   movie_file_id=1, server_path=path, local_path=path, release_group=None,
                                   now=0, settle_minutes=0)
    it.update(kw)
    return it


class MovieItemTests(unittest.TestCase):
    def make_queue(self, path):
        return AutoQueue(path)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.q = self.make_queue(Path(self.tmp.name) / "q.json")
        self.q.load()

    def tearDown(self):
        self.tmp.cleanup()

    def test_radarr_webhook_builds_movie_item(self):
        items = automation.items_from_radarr_webhook(RADARR_PAYLOAD, lambda p: p.replace("/m", "Y:"), 1000, 0)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual((it["kind"], it["movie_id"], it["title"], it["year"], it["tmdb_id"], it["movie_file_id"]),
                         ("movie", 42, "Coyote vs. Acme", 2026, 1001, 9))
        self.assertEqual(it["local_path"], "Y:/Filmes/C/Coyote vs. Acme (2026)/Coyote.vs.Acme.(2026).WEBDL-1080p.DUAL-BiOMA.mkv")
        self.assertEqual(it["sonarr_path"], RADARR_PAYLOAD["movieFile"]["path"])
        self.assertEqual((it["release_group"], it["status"], it["available_at"]), ("BiOMA", "pending", 1000))

    def test_radarr_webhook_ignores_other_events_and_missing_path(self):
        self.assertEqual(automation.items_from_radarr_webhook(dict(RADARR_PAYLOAD, eventType="Test"), str, 0, 0), [])
        no_path = dict(RADARR_PAYLOAD, movieFile={"id": 9})
        self.assertEqual(automation.items_from_radarr_webhook(no_path, str, 0, 0), [])

    def test_movie_upgrade_replaces_only_same_movie(self):
        self.q.add([_movie(42, "Y:/F/a.mkv"), _movie(43, "Y:/F/b.mkv")])
        self.q.add([_movie(42, "Y:/F/a2.mkv")])
        self.assertEqual(sorted(p["local_path"] for p in self.q.by_status("pending")), ["Y:/F/a2.mkv", "Y:/F/b.mkv"])

    def test_movie_does_not_replace_episode(self):
        self.q.add([_item(series_id=None, season=0, episode=0, path="Y:/S/x.mkv")])
        self.q.add([_movie(42, "Y:/F/a.mkv")])
        self.assertEqual(len(self.q.by_status("pending")), 2)

    def test_episode_does_not_replace_movie(self):
        self.q.add([_movie(None, "Y:/F/a.mkv")])
        self.q.add([_item(series_id=None, season=0, episode=0, path="Y:/S/x.mkv")])
        self.assertEqual(len(self.q.by_status("pending")), 2)

    def test_item_label_and_kind(self):
        legacy = _item()
        self.assertEqual(automation.item_kind(legacy), "episode")
        self.assertEqual(automation.item_label(legacy), "Andor S02E01")
        self.assertEqual(automation.item_kind(_movie()), "movie")
        self.assertEqual(automation.item_label(_movie()), "Avatar (2009)")

    def test_movie_is_playing(self):
        sess = [{"type": "movie", "title": "Avatar", "year": 2009, "file": "/srv/other.mkv"}]
        self.assertTrue(automation.movie_is_playing(sess, "avatar", 2009, "/srv/x.mkv"))
        self.assertTrue(automation.movie_is_playing([{"file": "/srv/X.mkv"}], "Outro", 2000, "/srv/x.mkv"))
        self.assertFalse(automation.movie_is_playing(sess, "Avatar", 2022, "/srv/x.mkv"))
        ep = [{"type": "episode", "title": "Avatar", "year": 2009, "grandparentTitle": "Avatar"}]
        self.assertFalse(automation.movie_is_playing(ep, "Avatar", 2009, "/srv/x.mkv"))


if __name__ == "__main__":
    unittest.main()
