"""Issue #18: Radarr/Sonarr moved or renamed the file while it waited in the queue. The item kept looking for
the old path and failed after 24 h although the file existed."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from automation import AutoQueue, new_item, new_movie_item  # noqa: E402
from automation_worker import AutoWorker  # noqa: E402
from test_automation_worker import NOON, FakeDeps  # noqa: E402

DAY = 24 * 3600


class MovedFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.q = AutoQueue(self.dir / "q.json")
        self.fake = FakeDeps(self.dir)
        self.replies = {}
        self.requests = []
        deps = self.fake.deps()
        deps.sonarr_request = deps.radarr_request = self._request
        deps.map_path = self._local
        self.worker = AutoWorker(self.q, deps)

    def _local(self, server_path):
        return str(self.dir / server_path.removeprefix("/m/"))

    def _request(self, path, params=None, **_):
        self.requests.append(path)
        reply = self.replies.get(path)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def _movie(self, server_path="/m/Filmes/A-NTb.mkv", created=NOON - 3600, **fields):
        item = new_movie_item(movie_id=5, tmdb_id=1, imdb_id=None, title="A", year=2017, movie_file_id=10,
                              server_path=server_path, local_path=self._local(server_path),
                              release_group="NTb", now=created, settle_minutes=0)
        item.update(fields)
        self.q.add([item])
        return item["id"]

    def _radarr_has(self, server_path, group="NTb", on_disk=True):
        self.replies["movie/5"] = {"id": 5, "movieFile": {"id": 11, "path": server_path, "releaseGroup": group}}
        local = Path(self._local(server_path))
        if on_disk:
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(b"x")
        return str(local)

    def test_moved_movie_is_converted_from_the_new_path(self):
        iid = self._movie(created=NOON - 2 * DAY)
        new = self._radarr_has("/m/Animacoes/A-NTb.mkv")
        self.worker.tick(NOON)
        item = self.q.get(iid)
        self.assertEqual(item["status"], "converting")
        self.assertEqual((item["sonarr_path"], item["local_path"], item["movie_file_id"]),
                         ("/m/Animacoes/A-NTb.mkv", new, 11))
        self.assertEqual(self.fake.started, [(new, "full")])

    def test_renamed_episode_is_converted_from_the_new_path(self):
        item = new_item(series_id=7, tvdb_id=1, series_title="S", season=2, episode=1, episode_file_id=1,
                        sonarr_path="/m/S/old-NTb.mkv", local_path=str(self.dir / "S" / "old-NTb.mkv"),
                        release_group="NTb", now=NOON - 3600, settle_minutes=0)
        self.q.add([item])
        self.replies["episode"] = [{"seasonNumber": 1, "episodeNumber": 1, "episodeFileId": 8},
                                   {"seasonNumber": 2, "episodeNumber": 1, "episodeFileId": 9}]
        self.replies["episodefile/9"] = {"id": 9, "path": "/m/S/new-NTb.mkv", "releaseGroup": "NTb"}
        (self.dir / "S").mkdir()
        (self.dir / "S" / "new-NTb.mkv").write_bytes(b"x")
        self.worker.tick(NOON)
        self.assertEqual(self.fake.started, [(str(self.dir / "S" / "new-NTb.mkv"), "full")])
        self.assertEqual(self.q.get(item["id"])["episode_file_id"], 9)

    def test_new_path_not_visible_yet_gets_its_own_24h(self):
        iid = self._movie(created=NOON - 2 * DAY)
        self._radarr_has("/m/Animacoes/A-NTb.mkv", on_disk=False)
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "pending")
        self.q.update(iid, available_at=0)
        self.worker.tick(NOON + DAY + 60)
        self.assertEqual(self.q.get(iid)["status"], "failed")

    def test_same_path_or_no_answer_keeps_the_24h_rule(self):
        for reply in ({"movieFile": {"id": 10, "path": "/m/Filmes/A-NTb.mkv"}}, {"hasFile": False}, None,
                      OSError("fora do ar")):
            with self.subTest(reply=reply):
                self.replies["movie/5"] = reply
                iid = self._movie()
                self.worker.tick(NOON)
                self.assertEqual(self.q.get(iid)["status"], "pending")
                self.q.update(iid, available_at=0, created_at=NOON - DAY - 60)
                self.worker.tick(NOON)
                self.assertEqual(self.q.get(iid)["status"], "failed")
        self.assertEqual(self.fake.started, [])

    def test_already_converted_file_is_skipped(self):
        iid = self._movie()
        self._radarr_has("/m/Filmes/A.DUAL-FeliX.mkv", group="FeliX")
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "skipped")
        self.assertEqual(self.fake.started, [])

    def test_new_path_already_queued_is_not_converted_twice(self):
        new = self._radarr_has("/m/Animacoes/A-NTb.mkv")
        other = self._movie("/m/Animacoes/A-NTb.mkv", created=NOON - 60)
        self.q.update(other, status="converted", swap_after=NOON + DAY)
        old = self._movie()
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(old)["status"], "skipped")
        self.assertEqual(self.q.get(other)["local_path"], new)
        self.assertEqual(self.fake.started, [])

    def test_mode_chosen_for_another_file_is_dropped(self):
        """Without a size to compare, an Acervo mode follows a move but not a different file name."""
        for new, mode in (("/m/Animacoes/A-NTb.mkv", "legendas"), ("/m/Filmes/A.2160p-XYZ.mkv", "full")):
            with self.subTest(new=new):
                iid = self._movie(forced_mode="legendas", forced_size=None)
                local = self._radarr_has(new)
                self.worker.tick(NOON)
                self.assertEqual(self.fake.started[-1], (local, mode))
                self.q.remove(iid)

    def test_reconversion_keeps_its_path(self):
        """Radarr may point at the broken converted file the user asked to replace."""
        iid = self._movie(reconvert=True)
        self._radarr_has("/m/Filmes/A.DUAL-FeliX.mkv", group="FeliX")
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["sonarr_path"], "/m/Filmes/A-NTb.mkv")
        self.assertEqual(self.fake.started, [])

    def test_file_in_place_asks_nothing(self):
        (self.dir / "Filmes").mkdir()
        (self.dir / "Filmes" / "A-NTb.mkv").write_bytes(b"x")
        self._movie()
        self.worker.tick(NOON)
        self.assertEqual(self.requests, [])
        self.assertEqual(len(self.fake.started), 1)


if __name__ == "__main__":
    unittest.main()
