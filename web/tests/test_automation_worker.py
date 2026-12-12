import io
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import automation_worker  # noqa: E402
from automation import AutoQueue, new_item  # noqa: E402
from automation_worker import AutoWorker, WorkerDeps, plex_sessions, sonarr_history_items  # noqa: E402

NOON = datetime(2026, 1, 1, 12, 0).timestamp()


class FakeDeps:
    def __init__(self, tmpdir: Path):
        self.tmpdir = tmpdir
        self.config = {"paused": False, "window_start": "00:00", "window_end": "23:59",
                       "skip_groups": ["FeliX", "FLiX"], "plex_url": "http://plex:32400", "plex_token": "t",
                       "recheck_minutes": 2, "scan_minutes": 2}
        self.running = None
        self.analysis = {"recommended_mode": "full"}
        self.analysis_by_name = {}
        self.started = []
        self.batches = []
        self.jobs = {}
        self.sessions = []
        self.sessions_error = None
        self.deleted = []
        self.rescanned = []
        self.refreshed = []
        self.logs = []
        self.history_id = 0
        self.remote_files = set()
        self.remote_error = None
        self.remote_deleted = []
        self.radarr_rescanned = []
        self.radarr_history_id = 0
        self.radarr_records = None
        self.radarr_error = None
        self.sonarr_calls = 0

    def deps(self) -> WorkerDeps:
        return WorkerDeps(
            get_config=lambda: dict(self.config),
            running_job_id=lambda: self.running,
            analyze=lambda path: dict(self.analysis_by_name.get(Path(path).name, self.analysis)),
            start_job=self._start,
            job_state=lambda job_id: self.jobs.get(job_id),
            plex_sessions=self._sessions,
            delete_file=self.deleted.append,
            sonarr_rescan=self.rescanned.append,
            plex_refresh=self.refreshed.append,
            log=self.logs.append,
            save_history_id=lambda v: setattr(self, "history_id", v),
            sonarr_request=lambda *a, **k: [],
            map_path=lambda p: p,
            remote_exists=self._remote_exists,
            remote_delete=self.remote_deleted.append,
            radarr_request=self._radarr_request,
            radarr_rescan=self.radarr_rescanned.append,
            save_radarr_history_id=lambda v: setattr(self, "radarr_history_id", v),
        )

    def _radarr_request(self, path, params=None, **k):
        if self.radarr_error:
            raise self.radarr_error
        return self.radarr_records or {"records": []}

    def _remote_exists(self, remote):
        if self.remote_error:
            raise self.remote_error
        return remote in self.remote_files

    def _start(self, items, mode):
        items = [items] if isinstance(items, dict) else items
        self.batches.append([(i["local_path"], i.get("rclone_src"), mode) for i in items])
        self.started.extend((i["local_path"], mode) for i in items)
        return "job1"

    def _sessions(self):
        if self.sessions_error:
            raise self.sessions_error
        return self.sessions

    def file(self, name: str) -> str:
        p = self.tmpdir / name
        p.write_bytes(b"x")
        return str(p)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.q = AutoQueue(self.dir / "q.json")
        self.q.load()
        self.fake = FakeDeps(self.dir)
        self.worker = AutoWorker(self.q, self.fake.deps())

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, local_path, sonarr_path="/m/Andor/S02E01.mkv", group=None, created=None):
        it = new_item(series_id=7, tvdb_id=393189, series_title="Andor", season=2, episode=1,
                      episode_file_id=1, sonarr_path=sonarr_path, local_path=local_path,
                      release_group=group, now=created if created is not None else NOON - 3600, settle_minutes=0)
        self.q.add([it])
        return it["id"]

    def test_optimized_group_skipped(self):
        iid = self.add(self.fake.file("Andor.S02E01-FLiX.mkv"))
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "skipped")
        self.assertEqual(self.fake.started, [])

    def test_starts_job_when_idle(self):
        path = self.fake.file("Andor.S02E01-NTb.mkv")
        iid = self.add(path)
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual((it["status"], it["job_id"], it["mode"]), ("converting", "job1", "full"))
        self.assertEqual(self.fake.started, [(path, "full")])

    def test_start_clears_previous_attempt_error(self):
        iid = self.add(self.fake.file("Andor.S02E01-NTb.mkv"))
        self.q.update(iid, error="conversao falhou (Movimentação: ...)")
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual(it["status"], "converting")
        self.assertIsNone(it.get("error"))

    def test_analysis_skip(self):
        iid = self.add(self.fake.file("Andor.S02E01-NTb.mkv"))
        self.fake.analysis = {"recommended_mode": "skip", "skip_reason": "já no padrão"}
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "skipped")

    def test_waits_when_job_running(self):
        iid = self.add(self.fake.file("a-NTb.mkv"))
        self.fake.running = "manual-job"
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "pending")
        self.assertEqual(self.fake.started, [])

    def test_respects_pause_and_window(self):
        iid = self.add(self.fake.file("a-NTb.mkv"))
        self.fake.config["paused"] = True
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "pending")
        self.fake.config.update(paused=False, window_start="01:00", window_end="06:00")
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "pending")
        self.assertEqual(self.fake.started, [])

    def test_missing_file_rescheduled_then_failed_after_24h(self):
        iid = self.add(str(self.dir / "missing.mkv"), created=NOON - 3600)
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual(it["status"], "pending")
        self.assertEqual(it["available_at"], NOON + 120)
        self.q.update(iid, available_at=0, created_at=NOON - 90000)
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "failed")

    def test_unmapped_linux_path_fails(self):
        iid = self.add("/home/usuario/MergerFS/Andor/S02E01.mkv", sonarr_path="/home/usuario/MergerFS/Andor/S02E01.mkv")
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual(it["status"], "failed")
        self.assertIn("sonarr_path_root", it["error"])

    def _converted(self):
        original = self.fake.file("Andor.S02E01-NTb.mkv")
        iid = self.add(original)
        self.q.update(iid, status="converted", output="Y:/Andor/new-FeliX.mkv", swap_after=0)
        return iid, original

    def test_converted_swaps_when_not_playing(self):
        iid, original = self._converted()
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "done")
        self.assertEqual(self.fake.deleted, [original])
        self.assertEqual(self.fake.rescanned, [7])
        self.assertEqual(self.fake.refreshed, ["/m/Andor"])

    def test_converted_waits_while_playing(self):
        iid, _ = self._converted()
        self.fake.sessions = [{"grandparentTitle": "Andor", "parentIndex": 2, "index": 1, "file": None}]
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual(it["status"], "converted")
        self.assertEqual(it["swap_after"], NOON + 300)
        self.assertEqual(self.fake.deleted, [])

    def test_plex_error_does_not_delete(self):
        iid, _ = self._converted()
        self.fake.sessions_error = OSError("down")
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual(it["status"], "converted")
        self.assertEqual(it["swap_after"], NOON + 300)
        self.assertEqual(self.fake.deleted, [])

    def test_no_plex_configured_swaps_directly(self):
        iid, original = self._converted()
        self.fake.config["plex_url"] = ""
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "done")
        self.assertEqual(self.fake.deleted, [original])
        self.assertEqual(self.fake.refreshed, [])

    def test_conversion_success_marks_converted(self):
        iid = self.add(self.fake.file("a-NTb.mkv"))
        self.q.update(iid, status="converting", job_id="job1")
        self.fake.jobs["job1"] = {"running": False, "exit_code": 0,
                                  "series_events": [{"status": "success", "output": "Y:/x-FeliX.mkv"}]}
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual((it["status"], it["output"]), ("converted", "Y:/x-FeliX.mkv"))

    def test_conversion_failure_is_not_retried(self):
        iid = self.add(self.fake.file("a-NTb.mkv"))
        self.q.update(iid, status="converting", job_id="job1")
        self.fake.jobs["job1"] = {"running": False, "exit_code": 1, "series_events": []}
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual((it["status"], it["attempts"]), ("failed", 1))

    def test_failed_item_keeps_its_last_job_for_the_log(self):
        iid = self.add(self.fake.file("a-NTb.mkv"))
        self.q.update(iid, status="converting", job_id="job1", attempts=5)
        self.fake.jobs["job1"] = {"running": False, "exit_code": 1, "series_events": []}
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual((it["status"], it["job_id"], it["last_job_id"]), ("failed", None, "job1"))

    def test_retried_item_keeps_its_last_job_for_the_log(self):
        iid = self.add(self.fake.file("a-NTb.mkv"))
        self.q.update(iid, status="converting", job_id="job1")
        self.fake.jobs["job1"] = {"running": False, "exit_code": 1, "series_events": []}
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["last_job_id"], "job1")

    def test_converting_waits_while_job_running(self):
        iid = self.add(self.fake.file("a-NTb.mkv"))
        self.q.update(iid, status="converting", job_id="job1")
        self.fake.jobs["job1"] = {"running": True, "exit_code": None, "series_events": []}
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "converting")

    def test_lost_job_goes_back_to_pending(self):
        iid = self.add(self.fake.file("a-NTb.mkv"))
        self.q.update(iid, status="converting", job_id="gone")
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "pending")


class RcloneFallbackTests(unittest.TestCase):
    """RaiDrive (Y:) can keep a stale folder listing for hours; rclone sees the Drive directly."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.q = AutoQueue(self.dir / "q.json")
        self.q.load()
        self.fake = FakeDeps(self.dir)
        self.fake.config.update(rclone_remote="gd:", rclone_local_root=str(self.dir))
        self.worker = AutoWorker(self.q, self.fake.deps())
        self.fake.analysis = {"recommended_mode": "audio"}

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, local_path):
        it = new_item(series_id=7, tvdb_id=393189, series_title="Andor", season=2, episode=1,
                      episode_file_id=1, sonarr_path="/m/Series/Andor/S02E01-NTb.mkv", local_path=local_path,
                      release_group="NTb", now=NOON - 60, settle_minutes=0)
        self.q.add([it])
        return it["id"]

    def test_missing_on_mount_but_on_drive_starts_full_job_via_rclone(self):
        local = str(self.dir / "Series" / "Andor" / "S02E01-NTb.mkv")
        self.fake.remote_files.add("gd:Series/Andor/S02E01-NTb.mkv")
        iid = self.add(local)
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual((it["status"], it["mode"]), ("converting", "full"))
        self.assertEqual(it["rclone_src"], "gd:Series/Andor/S02E01-NTb.mkv")
        self.assertEqual(self.fake.started, [(local, "full")])

    def test_missing_everywhere_waits(self):
        iid = self.add(str(self.dir / "Series" / "x-NTb.mkv"))
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual((it["status"], it["available_at"]), ("pending", NOON + 120))
        self.assertNotIn("rclone_src", it)
        self.assertEqual(self.fake.started, [])

    def test_rclone_error_waits(self):
        iid = self.add(str(self.dir / "Series" / "x-NTb.mkv"))
        self.fake.remote_error = RuntimeError("rclone nao encontrado")
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual(it["status"], "pending")
        self.assertIn("rclone nao encontrado", it["note"])

    def test_without_rclone_config_only_waits(self):
        self.fake.config.update(rclone_remote="", rclone_local_root="")
        local = str(self.dir / "Series" / "Andor" / "S02E01-NTb.mkv")
        self.fake.remote_files.add("gd:Series/Andor/S02E01-NTb.mkv")
        iid = self.add(local)
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "pending")

    def test_local_file_still_uses_analysis(self):
        local = self.fake.file("S02E01-NTb.mkv")
        iid = self.add(local)
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual((it["status"], it["mode"]), ("converting", "audio"))
        self.assertNotIn("rclone_src", it)

    def test_swap_deletes_original_via_rclone_when_mount_is_stale(self):
        iid = self.add(str(self.dir / "Series" / "Andor" / "S02E01-NTb.mkv"))
        self.q.update(iid, status="converted", output="Y:/Andor/new-FeliX.mkv", swap_after=0,
                      rclone_src="gd:Series/Andor/S02E01-NTb.mkv")
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(iid)["status"], "done")
        self.assertEqual(self.fake.remote_deleted, ["gd:Series/Andor/S02E01-NTb.mkv"])
        self.assertEqual(self.fake.deleted, [])

    def test_swap_prefers_local_delete_when_visible(self):
        local = self.fake.file("S02E01-NTb.mkv")
        iid = self.add(local)
        self.q.update(iid, status="converted", output="Y:/Andor/new-FeliX.mkv", swap_after=0, rclone_src="gd:S02E01-NTb.mkv")
        self.worker.tick(NOON)
        self.assertEqual(self.fake.deleted, [local])
        self.assertEqual(self.fake.remote_deleted, [])

    def test_remote_delete_failure_postpones(self):
        iid = self.add(str(self.dir / "gone.mkv"))
        self.q.update(iid, status="converted", output="Y:/n-FeliX.mkv", swap_after=0, rclone_src="gd:gone.mkv")

        def boom(_):
            raise RuntimeError("quota")
        self.worker.deps.remote_delete = boom
        self.worker.tick(NOON)
        it = self.q.get(iid)
        self.assertEqual(it["status"], "converted")
        self.assertIn("quota", it["note"])


class RclonePathTests(unittest.TestCase):
    def test_windows_mapping(self):
        from automation import rclone_remote_path
        local = "Y:\\NetFelix\\Netfelix-Midias\\Series\\G\\The Gilded Age (2022)\\a.mkv"
        self.assertEqual(rclone_remote_path(local, "Y:\\NetFelix", "netfelix:"),
                         "netfelix:Netfelix-Midias/Series/G/The Gilded Age (2022)/a.mkv")
        self.assertEqual(rclone_remote_path(local, "y:\\netfelix\\", "gd:base"),
                         "gd:base/Netfelix-Midias/Series/G/The Gilded Age (2022)/a.mkv")
        self.assertIsNone(rclone_remote_path(local, "Z:\\Outro", "gd:"))
        self.assertIsNone(rclone_remote_path(local, "", "gd:"))
        self.assertIsNone(rclone_remote_path(local, "Y:\\NetFelix", ""))
        self.assertIsNone(rclone_remote_path("Y:\\NetFelixOutro\\a.mkv", "Y:\\NetFelix", "gd:"))


class RcloneClientTests(unittest.TestCase):
    def _proc(self, code, err=""):
        return mock.Mock(returncode=code, stdout="", stderr=err)

    def test_exists_codes(self):
        with mock.patch.object(automation_worker.subprocess, "run", return_value=self._proc(0)) as run:
            self.assertTrue(automation_worker.rclone_exists("gd:a.mkv"))
        self.assertEqual(run.call_args[0][0][:4], ["rclone", "lsjson", "--stat", "gd:a.mkv"])
        for code in (3, 4):
            with mock.patch.object(automation_worker.subprocess, "run", return_value=self._proc(code)):
                self.assertFalse(automation_worker.rclone_exists("gd:a.mkv"))
        with mock.patch.object(automation_worker.subprocess, "run", return_value=self._proc(1, "auth failed")):
            with self.assertRaises(RuntimeError):
                automation_worker.rclone_exists("gd:a.mkv")

    def test_delete_codes(self):
        with mock.patch.object(automation_worker.subprocess, "run", return_value=self._proc(0)) as run:
            automation_worker.rclone_delete("gd:a.mkv")
        self.assertEqual(run.call_args[0][0][:3], ["rclone", "deletefile", "gd:a.mkv"])
        with mock.patch.object(automation_worker.subprocess, "run", return_value=self._proc(4)):
            automation_worker.rclone_delete("gd:a.mkv")  # already gone = ok
        with mock.patch.object(automation_worker.subprocess, "run", return_value=self._proc(1, "x")):
            with self.assertRaises(RuntimeError):
                automation_worker.rclone_delete("gd:a.mkv")


class ScanIntervalTests(unittest.TestCase):
    def test_scan_due_uses_config_minutes(self):
        with tempfile.TemporaryDirectory() as d:
            q = AutoQueue(Path(d) / "q.json")
            fake = FakeDeps(Path(d))
            w = AutoWorker(q, fake.deps())
            self.assertTrue(w.scan_due(1000.0))
            w._last_history_scan = 1000.0
            self.assertFalse(w.scan_due(1000.0 + 119))
            self.assertTrue(w.scan_due(1000.0 + 120))


class SettleZeroTests(unittest.TestCase):
    def test_scan_history_settle_zero_is_immediate(self):
        with tempfile.TemporaryDirectory() as d:
            q = AutoQueue(Path(d) / "q.json")
            fake = FakeDeps(Path(d))
            fake.config.update(last_history_id=5, settle_minutes=0)
            records = {"records": [{"id": 6, "series": {"id": 1, "title": "X"}, "episode": {"seasonNumber": 1, "episodeNumber": 1},
                                    "data": {"importedPath": "/m/x.mkv"}}]}
            deps = fake.deps()
            deps.sonarr_request = lambda *a, **k: records
            w = AutoWorker(q, deps)
            self.assertEqual(w.scan_history(1000.0), 1)
            item = q.all()[0]
            self.assertEqual(item["available_at"], 1000.0)


class ClientTests(unittest.TestCase):
    def test_plex_sessions_parsing(self):
        body = {"MediaContainer": {"Metadata": [{"grandparentTitle": "Andor", "parentIndex": 2, "index": 1,
                                                  "Media": [{"Part": [{"file": "/m/a.mkv"}]}]}]}}
        resp = mock.MagicMock()
        resp.__enter__.return_value = io.BytesIO(json.dumps(body).encode())
        with mock.patch("automation_worker.urlopen", return_value=resp) as m:
            out = plex_sessions("http://plex:32400/", "tok")
        req = m.call_args[0][0]
        self.assertEqual(req.full_url, "http://plex:32400/status/sessions")
        self.assertEqual(req.get_header("X-plex-token"), "tok")
        self.assertEqual(out, [{"type": None, "title": None, "year": None, "grandparentTitle": "Andor",
                                "parentIndex": 2, "index": 1, "file": "/m/a.mkv"}])

    def test_plex_sessions_movie_fields(self):
        body = {"MediaContainer": {"Metadata": [{"type": "movie", "title": "Avatar", "year": 2009,
                                                  "Media": [{"Part": [{"file": "/m/Avatar.mkv"}]}]}]}}
        resp = mock.MagicMock()
        resp.__enter__.return_value = io.BytesIO(json.dumps(body).encode())
        with mock.patch("automation_worker.urlopen", return_value=resp):
            out = plex_sessions("http://plex:32400", "tok")
        self.assertEqual((out[0]["type"], out[0]["title"], out[0]["year"], out[0]["file"]),
                         ("movie", "Avatar", 2009, "/m/Avatar.mkv"))

    def test_plex_sessions_empty(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value = io.BytesIO(b'{"MediaContainer": {"size": 0}}')
        with mock.patch("automation_worker.urlopen", return_value=resp):
            self.assertEqual(plex_sessions("http://plex:32400", "tok"), [])

    def test_history_items(self):
        records = {"records": [
            {"id": 12, "eventType": "downloadFolderImported", "seriesId": 7,
             "series": {"id": 7, "title": "Andor", "tvdbId": 1},
             "episode": {"seasonNumber": 2, "episodeNumber": 3},
             "data": {"importedPath": "/m/Andor/S02E03-NTb.mkv", "releaseGroup": "NTb"}},
            {"id": 10, "eventType": "downloadFolderImported", "seriesId": 7,
             "series": {"id": 7, "title": "Andor", "tvdbId": 1},
             "episode": {"seasonNumber": 2, "episodeNumber": 2},
             "data": {"importedPath": "/m/Andor/S02E02-NTb.mkv"}},
        ]}
        items, max_id = sonarr_history_items(lambda path, params=None, **k: records, 10,
                                             lambda p: p.replace("/m", "Y:"), 1000, 15)
        self.assertEqual(max_id, 12)
        self.assertEqual([(i["episode"], i["local_path"], i["release_group"]) for i in items],
                         [(3, "Y:/Andor/S02E03-NTb.mkv", "NTb")])

    def test_history_first_run_only_sets_baseline(self):
        records = {"records": [{"id": 50, "series": {"id": 1}, "episode": {}, "data": {"importedPath": "/m/x.mkv"}}]}
        items, max_id = sonarr_history_items(lambda path, params=None, **k: records, 0, str, 0, 15)
        self.assertEqual((items, max_id), ([], 50))


class _QueueCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.q = AutoQueue(self.dir / "q.json")
        self.q.load()
        self.fake = FakeDeps(self.dir)
        self.fake.config.update(rclone_remote="gd:", rclone_local_root=str(self.dir))
        self.worker = AutoWorker(self.q, self.fake.deps())

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, name, series_id=7, episode=1, exists=True, created=NOON - 600):
        local = self.fake.file(name) if exists else str(self.dir / name)
        it = new_item(series_id=series_id, tvdb_id=1, series_title=f"S{series_id}", season=1, episode=episode,
                      episode_file_id=episode, sonarr_path=f"/m/{name}", local_path=local,
                      release_group="NTb", now=created, settle_minutes=0)
        self.q.add([it])
        return it["id"], local


class BatchTests(_QueueCase):
    """A season pack imported at once is converted in one job (the runner pre-downloads the next file)."""

    def test_same_series_ready_items_go_in_one_job(self):
        a, pa = self.add("A.S01E01-NTb.mkv", episode=1)
        b, pb = self.add("A.S01E02-NTb.mkv", episode=2, created=NOON - 500)
        other, _ = self.add("B.S01E01-NTb.mkv", series_id=8, created=NOON - 550)
        self.worker.tick(NOON)
        self.assertEqual(self.fake.batches, [[(pa, None, "full"), (pb, None, "full")]])
        self.assertEqual({self.q.get(a)["status"], self.q.get(b)["status"]}, {"converting"})
        self.assertIn("lote de 2", self.q.get(b)["note"])
        self.assertEqual(self.q.get(other)["status"], "pending")
        self.assertTrue(any("Convertendo lote de 2" in line for line in self.fake.logs))

    def test_batch_only_takes_same_mode(self):
        a, pa = self.add("A.S01E01-NTb.mkv", episode=1)
        b, _ = self.add("A.S01E02-NTb.mkv", episode=2)
        self.fake.analysis_by_name["A.S01E02-NTb.mkv"] = {"recommended_mode": "audio"}
        self.worker.tick(NOON)
        self.assertEqual(self.fake.batches, [[(pa, None, "full")]])
        self.assertEqual(self.q.get(b)["status"], "pending")

    def test_batch_mixes_mount_and_rclone_sources(self):
        a, pa = self.add("A.S01E01-NTb.mkv", episode=1)
        b, pb = self.add("A.S01E02-NTb.mkv", episode=2, exists=False)
        self.fake.remote_files.add("gd:A.S01E02-NTb.mkv")
        self.worker.tick(NOON)
        self.assertEqual(self.fake.batches, [[(pa, None, "full"), (pb, "gd:A.S01E02-NTb.mkv", "full")]])
        self.assertEqual(self.q.get(b)["rclone_src"], "gd:A.S01E02-NTb.mkv")

    def test_batch_is_capped(self):
        for n in range(1, automation_worker.BATCH_MAX + 3):
            self.add(f"A.S01E{n:02d}-NTb.mkv", episode=n, created=NOON - 1000 + n)
        self.worker.tick(NOON)
        self.assertEqual(len(self.fake.batches[0]), automation_worker.BATCH_MAX)
        self.assertEqual(len(self.q.by_status("pending")), 2)

    def test_items_convert_one_by_one_while_job_runs(self):
        a, pa = self.add("A.S01E01-NTb.mkv", episode=1)
        b, pb = self.add("A.S01E02-NTb.mkv", episode=2)
        self.worker.tick(NOON)
        unc = "\\\\RaiDrive\\Shared\\A.S01E01-NTb.mkv"
        self.fake.running = "job1"
        self.fake.jobs["job1"] = {"running": True, "exit_code": None, "series_events": [
            {"status": "success", "source": unc, "output": "Y:/A.S01E01.1080p-FeliX.mkv"}]}
        self.worker.tick(NOON + 30)
        self.assertEqual(self.q.get(a)["status"], "converted")
        self.assertEqual(self.q.get(b)["status"], "converting")
        self.worker.tick(NOON + 60)  # swap while the job keeps encoding the next one
        self.assertEqual(self.q.get(a)["status"], "done")
        self.assertEqual(self.fake.deleted, [pa])
        self.assertEqual(self.q.get(b)["status"], "converting")

    def test_finished_batch_failures_are_per_item(self):
        a, _ = self.add("A.S01E01-NTb.mkv", episode=1)
        b, _ = self.add("A.S01E02-NTb.mkv", episode=2)
        c, _ = self.add("A.S01E03-NTb.mkv", episode=3)
        self.worker.tick(NOON)
        self.fake.jobs["job1"] = {"running": False, "exit_code": 1, "series_events": [
            {"status": "success", "source": "x/A.S01E01-NTb.mkv", "output": "Y:/a-FeliX.mkv"},
            {"status": "failed", "source": "x/A.S01E02-NTb.mkv", "error": "Conversão (exit=1)"}]}
        self.worker.tick(NOON + 30)
        self.assertEqual(self.q.get(a)["status"], "converted")
        self.assertEqual((self.q.get(b)["status"], self.q.get(b)["attempts"]), ("failed", 1))
        self.assertIn("Conversão (exit=1)", self.q.get(b)["error"])
        # E03 was never tried (the batch ended first): back to the queue without an attempt
        self.assertEqual((self.q.get(c)["status"], int(self.q.get(c).get("attempts") or 0)), ("pending", 0))

    def test_failed_event_while_running_fails_that_item(self):
        a, _ = self.add("A.S01E01-NTb.mkv", episode=1)
        b, _ = self.add("A.S01E02-NTb.mkv", episode=2)
        self.worker.tick(NOON)
        self.fake.running = "job1"
        self.fake.jobs["job1"] = {"running": True, "exit_code": None, "series_events": [
            {"status": "failed", "source": "x/A.S01E01-NTb.mkv", "error": "Cópia: boom"}]}
        self.worker.tick(NOON + 30)
        self.assertEqual(self.q.get(a)["status"], "failed")
        self.assertEqual(self.q.get(b)["status"], "converting")


class AccentMatchTests(_QueueCase):
    def test_event_with_mojibake_name_still_matches(self):
        a, _ = self.add("Avisa.Lá.que.Eu.Vou.S05E01-SiGLA.mkv", episode=1)
        self.worker.tick(NOON)
        broken = "Avisa.Lá.que.Eu.Vou.S05E01-SiGLA.mkv".encode("utf-8").decode("cp1252")
        self.fake.jobs["job1"] = {"running": False, "exit_code": 0, "series_events": [
            {"status": "success", "source": "\\\\RaiDrive\\" + broken, "output": "Y:/out-FeliX.mkv"},
            {"status": "success", "source": "\\\\RaiDrive\\Outro.S05E02-SiGLA.mkv", "output": "Y:/b-FeliX.mkv"}]}
        self.worker.tick(NOON + 30)
        it = self.q.get(a)
        self.assertEqual((it["status"], it["output"]), ("converted", "Y:/out-FeliX.mkv"))

    def test_nfd_name_matches(self):
        import unicodedata
        a, _ = self.add("Avisa.Lá.S05E01-SiGLA.mkv", episode=1)
        self.worker.tick(NOON)
        self.fake.jobs["job1"] = {"running": False, "exit_code": 0, "series_events": [
            {"status": "success", "source": "x/" + unicodedata.normalize("NFD", "Avisa.Lá.S05E01-SiGLA.mkv"),
             "output": "Y:/o.mkv"}, {"status": "success", "source": "x/other.mkv", "output": "Y:/p.mkv"}]}
        self.worker.tick(NOON + 30)
        self.assertEqual(self.q.get(a)["status"], "converted")


class RemoteAnalysisTests(_QueueCase):
    def setUp(self):
        super().setUp()
        self.remote_result = {"recommended_mode": "audio"}
        self.remote_calls = []

        def analyze_remote(path, remote):
            self.remote_calls.append(remote)
            if isinstance(self.remote_result, Exception):
                raise self.remote_result
            return dict(self.remote_result)

        deps = self.fake.deps()
        deps.analyze_remote = analyze_remote
        self.worker = AutoWorker(self.q, deps)

    def test_rclone_item_uses_remote_analysis_mode(self):
        a, pa = self.add("Simpsons.S38E08-SiGLA.mkv", exists=False)
        self.fake.remote_files.add("gd:Simpsons.S38E08-SiGLA.mkv")
        self.worker.tick(NOON)
        self.assertEqual(self.remote_calls, ["gd:Simpsons.S38E08-SiGLA.mkv"])
        self.assertEqual(self.fake.batches, [[(pa, "gd:Simpsons.S38E08-SiGLA.mkv", "audio")]])
        self.assertEqual(self.q.get(a)["mode"], "audio")

    def test_remote_analysis_failure_falls_back_to_full(self):
        self.remote_result = RuntimeError("rclone cat falhou")
        a, pa = self.add("Simpsons.S38E08-SiGLA.mkv", exists=False)
        self.fake.remote_files.add("gd:Simpsons.S38E08-SiGLA.mkv")
        self.worker.tick(NOON)
        self.assertEqual(self.fake.batches, [[(pa, "gd:Simpsons.S38E08-SiGLA.mkv", "full")]])
        self.assertTrue(any("Analise via rclone falhou" in l for l in self.fake.logs))

    def test_remote_analysis_skip(self):
        self.remote_result = {"recommended_mode": "skip", "skip_reason": "ja no padrao"}
        a, _ = self.add("Simpsons.S38E08-SiGLA.mkv", exists=False)
        self.fake.remote_files.add("gd:Simpsons.S38E08-SiGLA.mkv")
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(a)["status"], "skipped")
        self.assertEqual(self.fake.batches, [])


class AcervoItemTests(_QueueCase):
    """Acervo items carry the mode the user chose and may run outside the time window."""

    def setUp(self):
        super().setUp()
        self.analyzed, self.remote_calls = [], []
        deps = self.fake.deps()
        deps.analyze = lambda path: self.analyzed.append(path) or {"recommended_mode": "full"}
        deps.analyze_remote = lambda path, remote: self.remote_calls.append(remote) or {"recommended_mode": "full"}
        self.worker = AutoWorker(self.q, deps)

    def mark(self, item_id, **fields):
        self.q.update(item_id, source="acervo", **fields)

    def test_forced_mode_skips_analysis(self):
        a, pa = self.add("Show.S01E01-NTb.mkv")
        self.mark(a, forced_mode="audio")
        self.worker.tick(NOON)
        self.assertEqual(self.analyzed, [])
        self.assertEqual(self.fake.started, [(pa, "audio")])
        self.assertEqual(self.q.get(a)["mode"], "audio")

    def test_forced_mode_still_skips_optimized(self):
        a, _ = self.add("Show.S01E01-FeliX.mkv")
        self.mark(a, forced_mode="audio")
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(a)["status"], "skipped")
        self.assertEqual(self.fake.started, [])

    def test_forced_mode_remote_skips_remote_analysis(self):
        a, pa = self.add("Show.S01E01-NTb.mkv", exists=False)
        self.fake.remote_files.add("gd:Show.S01E01-NTb.mkv")
        self.mark(a, forced_mode="legendas")
        self.worker.tick(NOON)
        self.assertEqual(self.remote_calls, [])
        self.assertEqual(self.fake.batches, [[(pa, "gd:Show.S01E01-NTb.mkv", "legendas")]])

    def test_batch_groups_by_forced_mode(self):
        a, pa = self.add("Show.S01E01-NTb.mkv", episode=1)
        b, pb = self.add("Show.S01E02-NTb.mkv", episode=2)
        c, pc = self.add("Show.S01E03-NTb.mkv", episode=3)
        self.mark(a, forced_mode="audio")
        self.mark(b, forced_mode="audio")
        self.mark(c, forced_mode="video")
        self.worker.tick(NOON)
        self.assertEqual(self.fake.batches, [[(pa, None, "audio"), (pb, None, "audio")]])

    def test_outside_window_only_ignore_window_items_start(self):
        self.fake.config.update(window_start="01:00", window_end="06:00")
        a, _ = self.add("Show.S01E01-NTb.mkv", episode=1, created=NOON - 900)
        b, pb = self.add("Other.S01E01-NTb.mkv", series_id=8, episode=1, created=NOON - 600)
        self.mark(b, forced_mode="audio", ignore_window=True)
        self.worker.tick(NOON)
        self.assertEqual(self.fake.started, [(pb, "audio")])
        self.assertEqual(self.q.get(a)["status"], "pending")

    def test_outside_window_batch_takes_only_ignore_window(self):
        self.fake.config.update(window_start="01:00", window_end="06:00")
        a, pa = self.add("Show.S01E01-NTb.mkv", episode=1)
        b, _ = self.add("Show.S01E02-NTb.mkv", episode=2)
        self.mark(a, forced_mode="audio", ignore_window=True)
        self.mark(b, forced_mode="audio")
        self.worker.tick(NOON)
        self.assertEqual(self.fake.batches, [[(pa, None, "audio")]])

    def test_automation_item_goes_before_older_acervo_items(self):
        a, _ = self.add("Show.S01E01-NTb.mkv", episode=1, created=NOON - 9000)
        self.mark(a, forced_mode="audio")
        b, pb = self.add("Other.S01E01-NTb.mkv", series_id=8, episode=1, created=NOON - 60)
        self.worker.tick(NOON)
        self.assertEqual(self.fake.started, [(pb, "full")])
        self.assertEqual(self.q.get(a)["status"], "pending")

    def test_acervo_waits_while_automation_item_is_settling(self):
        a, _ = self.add("Show.S01E01-NTb.mkv", episode=1, created=NOON - 9000)
        self.mark(a, forced_mode="audio")
        b, _ = self.add("Other.S01E01-NTb.mkv", series_id=8, episode=1, created=NOON - 60)
        self.q.update(b, available_at=NOON + 600)
        self.worker.tick(NOON)
        self.assertEqual(self.fake.started, [])
        self.assertEqual(self.q.get(a)["status"], "pending")

    def test_acervo_starts_when_no_automation_item_pending(self):
        a, pa = self.add("Show.S01E01-NTb.mkv", episode=1)
        self.mark(a, forced_mode="audio")
        b, _ = self.add("Other.S01E01-NTb.mkv", series_id=8, episode=1)
        self.q.update(b, status="done")
        c, _ = self.add("Third.S01E01-NTb.mkv", series_id=9, episode=1)
        self.q.update(c, status="failed")
        self.worker.tick(NOON)
        self.assertEqual(self.fake.started, [(pa, "audio")])

    def test_automation_batch_does_not_take_acervo_episodes(self):
        a, pa = self.add("Show.S01E01-NTb.mkv", episode=1, created=NOON - 600)
        b, _ = self.add("Show.S01E02-NTb.mkv", episode=2, created=NOON - 900)
        self.mark(b, forced_mode="full")
        self.worker.tick(NOON)
        self.assertEqual(self.fake.batches, [[(pa, None, "full")]])

    def test_outside_window_pending_automation_does_not_hold_ignore_window_acervo(self):
        self.fake.config.update(window_start="01:00", window_end="06:00")
        a, _ = self.add("Show.S01E01-NTb.mkv", episode=1)
        b, pb = self.add("Other.S01E01-NTb.mkv", series_id=8, episode=1)
        self.mark(b, forced_mode="audio", ignore_window=True)
        self.worker.tick(NOON)
        self.assertEqual(self.fake.started, [(pb, "audio")])

    def _running_acervo_batch(self, n=3):
        ids = []
        for e in range(1, n + 1):
            iid, _ = self.add(f"Show.S01E0{e}-NTb.mkv", episode=e, created=NOON - 9000)
            self.mark(iid, forced_mode="audio")
            ids.append(iid)
        self.worker.tick(NOON)
        self.assertEqual(len(self.fake.batches[0]), n)
        self.fake.running = "job1"
        self.fake.jobs["job1"] = {"running": True, "series_events": []}
        self.stops = []
        self.worker.deps.request_stop = lambda job_id: self.stops.append(job_id) or True
        return ids

    def test_automation_item_stops_acervo_batch_after_current_episode(self):
        ids = self._running_acervo_batch()
        auto, pauto = self.add("Other.S01E01-NTb.mkv", series_id=8, episode=1, created=NOON)
        self.worker.tick(NOON + 30)
        self.assertEqual(self.stops, ["job1"])
        self.worker.tick(NOON + 60)
        self.assertEqual(self.stops, ["job1"])  # asked once
        # runner finished E01 and stopped
        self.fake.running = None
        self.fake.jobs["job1"] = {"running": False, "exit_code": 0, "series_events": [
            {"source": self.q.get(ids[0])["local_path"], "status": "success", "output": "/out/E01-FeliX.mkv"}]}
        self.worker.tick(NOON + 90)
        self.assertEqual(self.q.get(ids[0])["status"], "converted")
        for iid in ids[1:]:
            item = self.q.get(iid)
            self.assertEqual(item["status"], "pending")
            self.assertEqual(int(item.get("attempts") or 0), 0)
            self.assertIn("continua depois", item["note"])
            self.assertEqual(item["resume_after"], [auto])
        self.worker.tick(NOON + 120)  # swaps E01
        self.worker.tick(NOON + 150)
        self.assertEqual(self.fake.batches[-1], [(pauto, None, "full")])
        # the automation item is done: the Acervo batch continues, ahead of the automation queue
        self.fake.running = None
        self.q.update(auto, status="done")
        newer, _ = self.add("Fourth.S01E01-NTb.mkv", series_id=9, episode=1, created=NOON + 160)
        self.q.update(newer, available_at=NOON + 9999)  # still settling: would hold the Acervo
        self.worker.tick(NOON + 180)
        self.assertEqual([p for p, _, _ in self.fake.batches[-1]], [self.q.get(i)["local_path"] for i in ids[1:]])
        self.assertIsNone(self.q.get(ids[1]).get("resume_after"))

    def test_pause_stops_running_batch_after_current_episode(self):
        ids = []
        for e in range(1, 4):
            iid, _ = self.add(f"Show.S01E0{e}-NTb.mkv", episode=e, created=NOON - 9000)
            ids.append(iid)
        self.worker.tick(NOON)
        self.assertEqual(len(self.fake.batches[0]), 3)
        self.fake.running = "job1"
        self.fake.jobs["job1"] = {"running": True, "series_events": []}
        stops = []
        self.worker.deps.request_stop = lambda job_id: stops.append(job_id) or True
        self.fake.config["paused"] = True
        self.worker.tick(NOON + 30)
        self.assertEqual(stops, ["job1"])
        self.worker.tick(NOON + 60)
        self.assertEqual(stops, ["job1"])  # asked once
        # runner finished E01 and stopped
        self.fake.running = None
        self.fake.jobs["job1"] = {"running": False, "exit_code": 0, "series_events": [
            {"source": self.q.get(ids[0])["local_path"], "status": "success", "output": "/out/E01-FeliX.mkv"}]}
        self.worker.tick(NOON + 90)
        self.assertEqual(self.q.get(ids[0])["status"], "converted")
        for iid in ids[1:]:
            item = self.q.get(iid)
            self.assertEqual(item["status"], "pending")
            self.assertEqual(int(item.get("attempts") or 0), 0)
            self.assertIn("pausa", item["note"])
            self.assertFalse(item.get("resume_after"))
        self.worker.tick(NOON + 120)  # still paused: swaps E01, starts nothing
        self.assertEqual(len(self.fake.batches), 1)
        self.fake.config["paused"] = False
        self.worker.tick(NOON + 150)
        self.assertEqual([p for p, _, _ in self.fake.batches[-1]], [self.q.get(i)["local_path"] for i in ids[1:]])

    def test_pause_does_not_stop_single_file_job(self):
        iid, _ = self.add("Show.S01E01-NTb.mkv", episode=1)
        self.worker.tick(NOON)
        self.fake.running = "job1"
        self.fake.jobs["job1"] = {"running": True, "series_events": []}
        stops = []
        self.worker.deps.request_stop = lambda job_id: stops.append(job_id) or True
        self.fake.config["paused"] = True
        self.worker.tick(NOON + 30)
        self.assertEqual(stops, [])

    def test_no_stop_without_pending_automation_item(self):
        self._running_acervo_batch()
        self.worker.tick(NOON + 30)
        self.assertEqual(self.stops, [])

    def test_automation_batch_is_never_stopped(self):
        a, _ = self.add("Show.S01E01-NTb.mkv", episode=1)
        b, _ = self.add("Show.S01E02-NTb.mkv", episode=2)
        self.worker.tick(NOON)
        self.fake.running = "job1"
        self.fake.jobs["job1"] = {"running": True, "series_events": []}
        stops = []
        self.worker.deps.request_stop = lambda job_id: stops.append(job_id) or True
        self.add("Other.S01E01-NTb.mkv", series_id=8, episode=1, created=NOON)
        self.worker.tick(NOON + 30)
        self.assertEqual(stops, [])

    def test_prioritized_item_goes_first_last_pushed_on_top(self):
        a, _ = self.add("Show.S01E01-NTb.mkv", episode=1, created=NOON - 900)
        b, pb = self.add("Other.S01E01-NTb.mkv", series_id=8, episode=1, created=NOON - 60)
        c, _ = self.add("Third.S01E01-NTb.mkv", series_id=9, episode=1, created=NOON - 30)
        self.mark(b, forced_mode="audio")
        self.q.update(c, priority_at=NOON - 20)
        self.q.update(b, priority_at=NOON - 10)  # acervo item, pushed last: not held by automation items
        self.worker.tick(NOON)
        self.assertEqual(self.fake.started, [(pb, "audio")])

    def test_prioritized_item_stops_automation_batch_after_current_episode(self):
        a, _ = self.add("Show.S01E01-NTb.mkv", episode=1)
        b, _ = self.add("Show.S01E02-NTb.mkv", episode=2)
        self.worker.tick(NOON)
        self.fake.running = "job1"
        self.fake.jobs["job1"] = {"running": True, "series_events": []}
        stops = []
        self.worker.deps.request_stop = lambda job_id: stops.append(job_id) or True
        p, pp = self.add("Other.S01E01-NTb.mkv", series_id=8, episode=1, created=NOON)
        self.worker.tick(NOON + 30)
        self.assertEqual(stops, [])  # automation item alone does not stop an automation batch
        self.q.update(p, priority_at=NOON + 40)
        self.worker.tick(NOON + 60)
        self.assertEqual(stops, ["job1"])
        self.fake.running = None
        self.fake.jobs["job1"] = {"running": False, "exit_code": 0, "series_events": [
            {"source": self.q.get(a)["local_path"], "status": "success", "output": "/out/E01-FeliX.mkv"}]}
        self.worker.tick(NOON + 90)
        self.assertEqual(self.q.get(b)["status"], "pending")
        self.assertIn("item com prioridade", self.q.get(b)["note"])
        self.assertEqual(self.q.get(b)["resume_after"], [p])
        self.worker.tick(NOON + 120)  # swaps E01
        self.worker.tick(NOON + 150)
        self.assertEqual(self.fake.batches[-1], [(pp, None, "full")])
        # the prioritized item is done: the batch continues before an older automation item
        self.fake.running = None
        self.q.update(p, status="done")
        older, _ = self.add("Fifth.S01E01-NTb.mkv", series_id=10, episode=1, created=NOON - 9000)
        self.worker.tick(NOON + 180)
        self.assertEqual(self.fake.batches[-1], [(self.q.get(b)["local_path"], None, "full")])

    def test_batch_with_prioritized_item_is_not_stopped_for_priority(self):
        a, _ = self.add("Show.S01E01-NTb.mkv", episode=1)
        b, _ = self.add("Show.S01E02-NTb.mkv", episode=2)
        self.q.update(a, priority_at=NOON - 5)
        self.worker.tick(NOON)
        self.fake.running = "job1"
        self.fake.jobs["job1"] = {"running": True, "series_events": []}
        stops = []
        self.worker.deps.request_stop = lambda job_id: stops.append(job_id) or True
        p, _ = self.add("Other.S01E01-NTb.mkv", series_id=8, episode=1, created=NOON)
        self.q.update(p, priority_at=NOON + 10)
        self.worker.tick(NOON + 30)
        self.assertEqual(stops, [])

    def test_reconvert_runs_ignored_group_original(self):
        a, pa = self.add("Show.S04E04-FLiX.mkv")
        self.q.update(a, reconvert=True)
        self.worker.tick(NOON)
        self.assertEqual(self.fake.started, [(pa, "full")])

    def test_ignored_group_skipped_without_reconvert(self):
        a, _ = self.add("Show.S04E04-FLiX.mkv")
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(a)["status"], "skipped")

    def test_paused_blocks_ignore_window_items(self):
        self.fake.config.update(paused=True, window_start="01:00", window_end="06:00")
        a, _ = self.add("Show.S01E01-NTb.mkv")
        self.mark(a, forced_mode="audio", ignore_window=True)
        self.worker.tick(NOON)
        self.assertEqual(self.fake.started, [])


    def test_forced_mode_dropped_when_local_file_changed(self):
        # Review #1: the file was replaced (upgrade, same name) after the Acervo analysis.
        a, pa = self.add("Show.S01E01-NTb.mkv")
        self.mark(a, forced_mode="audio", forced_size=999)  # analysed size; file on disk now has 1 byte
        self.worker.tick(NOON)
        self.assertEqual(self.analyzed, [pa])
        self.assertEqual(self.fake.started, [(pa, "full")])
        self.assertIsNone(self.q.get(a).get("forced_mode"))

    def test_forced_mode_kept_when_size_matches(self):
        a, pa = self.add("Show.S01E01-NTb.mkv")
        self.mark(a, forced_mode="audio", forced_size=1)
        self.worker.tick(NOON)
        self.assertEqual(self.analyzed, [])
        self.assertEqual(self.fake.started, [(pa, "audio")])

    def test_forced_mode_remote_dropped_when_drive_size_changed(self):
        a, pa = self.add("Show.S01E01-NTb.mkv", exists=False)
        self.fake.remote_files.add("gd:Show.S01E01-NTb.mkv")
        self.worker.deps.remote_size = lambda remote: 5000
        self.mark(a, forced_mode="legendas", forced_size=4000)
        self.worker.tick(NOON)
        self.assertEqual(self.remote_calls, ["gd:Show.S01E01-NTb.mkv"])
        self.assertEqual(self.fake.batches, [[(pa, "gd:Show.S01E01-NTb.mkv", "full")]])

    def test_forced_mode_remote_kept_when_drive_size_matches(self):
        a, pa = self.add("Show.S01E01-NTb.mkv", exists=False)
        self.fake.remote_files.add("gd:Show.S01E01-NTb.mkv")
        self.worker.deps.remote_size = lambda remote: 4000
        self.mark(a, forced_mode="legendas", forced_size=4000)
        self.worker.tick(NOON)
        self.assertEqual(self.remote_calls, [])
        self.assertEqual(self.fake.batches, [[(pa, "gd:Show.S01E01-NTb.mkv", "legendas")]])

class MovieWorkerTests(_QueueCase):
    def add_movie(self, name, movie_id=42, created=NOON - 600):
        local = self.fake.file(name)
        it = automation_worker.new_movie_item(
            movie_id=movie_id, tmdb_id=603, imdb_id=None, title="Avatar", year=2009, movie_file_id=1,
            server_path=f"/m/Filmes/{name}", local_path=local, release_group="C76", now=created, settle_minutes=0)
        self.q.add([it])
        return it["id"], local

    def test_movie_job_alone(self):
        m1, p1 = self.add_movie("Avatar.(2009)-C76.mkv", movie_id=1)
        m2, p2 = self.add_movie("Other.(2010)-C76.mkv", movie_id=2, created=NOON - 590)
        e1, _ = self.add("A.S01E01-NTb.mkv", episode=1, created=NOON - 580)
        self.worker.tick(NOON)
        self.assertEqual(self.fake.batches, [[(p1, None, "full")]])
        self.assertEqual(self.q.get(m2)["status"], "pending")

    def _converted_movie(self):
        mid, local = self.add_movie("Avatar.(2009)-C76.mkv")
        self.q.update(mid, status="converted", output="Y:/Avatar.(2009).1080p-FeliX.mkv", swap_after=NOON - 1)
        return mid, local

    def test_movie_swap_waits_while_playing(self):
        mid, _ = self._converted_movie()
        self.fake.sessions = [{"type": "movie", "title": "Avatar", "year": 2009, "file": "/srv/x.mkv"}]
        self.worker.tick(NOON)
        it = self.q.get(mid)
        self.assertEqual((it["status"], it["swap_after"]), ("converted", NOON + 300))

    def test_movie_swap_rescans_radarr(self):
        mid, local = self._converted_movie()
        self.fake.sessions = [{"type": "episode", "title": "Avatar", "year": 2009, "grandparentTitle": "Avatar",
                               "parentIndex": 0, "index": 0}]
        self.worker.tick(NOON)
        self.assertEqual(self.q.get(mid)["status"], "done")
        self.assertEqual(self.fake.deleted, [local])
        self.assertEqual((self.fake.radarr_rescanned, self.fake.rescanned), ([42], []))
        self.assertTrue(any("Concluido: Avatar (2009)" in l for l in self.fake.logs))

    def test_legacy_item_without_kind_is_episode(self):
        a, pa = self.add("A.S01E01-NTb.mkv", episode=1)
        b, pb = self.add("A.S01E02-NTb.mkv", episode=2)
        for iid in (a, b):
            it = self.q.get(iid)
            self.assertNotIn("kind", it)
        self.worker.tick(NOON)
        self.assertEqual(len(self.fake.batches[0]), 2)

    def test_radarr_scan_disabled(self):
        self.fake.config.update(radarr_enabled=False, radarr_last_history_id=5)
        self.fake.radarr_error = AssertionError("nao deveria consultar o Radarr")
        self.assertEqual(self.worker.scan_radarr_history(NOON), 0)

    def test_radarr_scan_queues_movies(self):
        self.fake.config.update(radarr_enabled=True, radarr_last_history_id=5)
        self.fake.radarr_records = {"records": [{"id": 6, "movieId": 42,
                                                 "movie": {"id": 42, "title": "Avatar", "year": 2009, "tmdbId": 19995},
                                                 "data": {"importedPath": "/m/Filmes/A/Avatar (2009)/a-C76.mkv",
                                                          "releaseGroup": "C76"}}]}
        self.assertEqual(self.worker.scan_radarr_history(NOON), 1)
        it = self.q.all()[0]
        self.assertEqual((it["kind"], it["movie_id"], it["title"], it["tmdb_id"]), ("movie", 42, "Avatar", 19995))
        self.assertEqual(self.fake.radarr_history_id, 6)

    def test_radarr_failure_keeps_sonarr_scan(self):
        self.fake.config.update(radarr_enabled=True, radarr_last_history_id=5, last_history_id=5)
        self.fake.radarr_error = RuntimeError("Radarr fora")
        calls = []
        deps = self.fake.deps()
        deps.sonarr_request = lambda *a, **k: calls.append(1) or {"records": []}
        w = AutoWorker(self.q, deps)
        w.scan_all(NOON)
        self.assertEqual(calls, [1])
        self.assertTrue(any("Radarr falhou" in l for l in self.fake.logs))


class RadarrHistoryTests(unittest.TestCase):
    def test_paging_and_baseline(self):
        def rec(i):
            return {"id": i, "movieId": i, "movie": {"id": i, "title": f"M{i}", "year": 2000, "tmdbId": i},
                    "data": {"importedPath": f"/m/F/{i}.mkv"}}
        pages = {1: [rec(i) for i in range(200, 150, -1)], 2: [rec(i) for i in range(150, 100, -1)]}
        calls = []

        def request(path, params=None, **k):
            calls.append((path, params["page"], params.get("includeMovie")))
            return {"records": pages.get(params["page"], [])}

        items, max_id = automation_worker.radarr_history_items(request, 120, str, 0, 0)
        self.assertEqual(max_id, 200)
        self.assertEqual([c[1] for c in calls], [1, 2])
        self.assertEqual(calls[0][2], "true")
        self.assertEqual([i["movie_id"] for i in items], list(range(121, 201)))
        calls.clear()
        self.assertEqual(automation_worker.radarr_history_items(request, 0, str, 0, 0), ([], 200))
        self.assertEqual(len(calls), 1)


class HistoryPagingTests(unittest.TestCase):
    def _records(self, ids):
        return [{"id": i, "series": {"id": 7, "title": "A", "tvdbId": 1},
                 "episode": {"seasonNumber": 1, "episodeNumber": i},
                 "data": {"importedPath": f"/m/A/{i}.mkv"}} for i in ids]

    def test_pages_back_until_since_id(self):
        pages = {1: list(range(200, 150, -1)), 2: list(range(150, 100, -1)), 3: list(range(100, 50, -1))}
        calls = []

        def request(path, params=None, **k):
            calls.append(params["page"])
            return {"records": self._records(pages.get(params["page"], []))}

        items, max_id = sonarr_history_items(request, 120, str, 0, 0)
        self.assertEqual(max_id, 200)
        self.assertEqual(calls, [1, 2])
        self.assertEqual([i["episode"] for i in items], list(range(121, 201)))

    def test_baseline_reads_one_page(self):
        calls = []

        def request(path, params=None, **k):
            calls.append(params["page"])
            return {"records": self._records(range(300, 250, -1))}

        self.assertEqual(sonarr_history_items(request, 0, str, 0, 0), ([], 300))
        self.assertEqual(calls, [1])

    def test_page_limit(self):
        def request(path, params=None, **k):
            top = 100000 - (params["page"] - 1) * 50
            return {"records": self._records(range(top, top - 50, -1))}

        items, _ = sonarr_history_items(request, 1, str, 0, 0)
        self.assertEqual(len(items), automation_worker.HISTORY_PAGE_SIZE * automation_worker.HISTORY_MAX_PAGES)


if __name__ == "__main__":
    unittest.main()


class UnmonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.q = AutoQueue(self.dir / "q.json")
        self.q.load()
        self.fake = FakeDeps(self.dir)
        self.fake.config["unmonitor_after"] = True
        self.unmonitor_answers = []
        self.unmonitored = []
        self.notified = []
        deps = self.fake.deps()
        deps.unmonitor = self._unmonitor
        deps.notify = lambda kind, data: self.notified.append((kind, data))
        self.worker = AutoWorker(self.q, deps)

    def tearDown(self):
        self.tmp.cleanup()

    def _unmonitor(self, item):
        self.unmonitored.append(item["id"])
        return self.unmonitor_answers.pop(0) if self.unmonitor_answers else "done"

    def _swapped(self):
        it = new_item(series_id=7, tvdb_id=1, series_title="Andor", season=2, episode=1, episode_file_id=1,
                      sonarr_path="/m/Andor/S02E01.mkv", local_path=self.fake.file("Andor.S02E01-NTb.mkv"),
                      release_group=None, now=NOON - 3600, settle_minutes=0)
        self.q.add([it])
        self.q.update(it["id"], status="converted", output="Y:/Andor/new-FeliX.mkv", swap_after=0)
        self.worker.tick(NOON)
        return it["id"]

    def test_swap_marks_unmonitor_pending(self):
        iid = self._swapped()
        it = self.q.get(iid)
        self.assertEqual((it["status"], it["unmonitor"]), ("done", "pending"))
        self.assertEqual(it["unmonitor_after"], NOON + 60)

    def test_swap_skips_when_disabled(self):
        self.fake.config["unmonitor_after"] = False
        iid = self._swapped()
        self.assertIsNone(self.q.get(iid).get("unmonitor"))

    def test_unmonitor_not_due_yet(self):
        self._swapped()
        self.worker.tick(NOON + 30)
        self.assertEqual(self.unmonitored, [])

    def test_unmonitor_done(self):
        iid = self._swapped()
        self.worker.tick(NOON + 61)
        self.assertEqual(self.q.get(iid)["unmonitor"], "done")
        self.assertEqual(self.unmonitored, [iid])

    def test_unmonitor_not_dual_keeps_monitored_without_retry(self):
        iid = self._swapped()
        self.unmonitor_answers = ["not_dual"] * 5
        self.worker.tick(NOON + 61)
        self.worker.tick(NOON + 10_000)
        it = self.q.get(iid)
        self.assertEqual(it["unmonitor"], "not_dual")
        self.assertEqual(len(self.unmonitored), 1)
        self.assertEqual(self.notified, [])
        self.assertIn("DUAL", it["note"])

    def test_unmonitor_waits_then_gives_up(self):
        iid = self._swapped()
        self.unmonitor_answers = ["wait"] * 20
        now = NOON + 61
        for _ in range(10):
            self.worker.tick(now)
            now += 121
        it = self.q.get(iid)
        self.assertEqual(it["unmonitor"], "gave_up")
        self.assertEqual(len(self.unmonitored), 10)
        self.assertEqual(len(self.notified), 1)
        self.worker.tick(now + 1000)
        self.assertEqual(len(self.unmonitored), 10)

    def test_unmonitor_error_counts_as_attempt(self):
        iid = self._swapped()
        self.worker.deps.unmonitor = lambda item: (_ for _ in ()).throw(OSError("sonarr down"))
        self.worker.tick(NOON + 61)
        it = self.q.get(iid)
        self.assertEqual((it["unmonitor"], it["unmonitor_attempts"]), ("pending", 1))
        self.assertIn("sonarr down", it["note"])

    def test_wait_triggers_new_rescan(self):
        self._swapped()
        rescans = len(self.fake.rescanned)
        self.unmonitor_answers = ["wait"]
        self.worker.tick(NOON + 61)
        self.assertEqual(len(self.fake.rescanned), rescans + 1)

    def test_toggle_off_stops_pending_unmonitor(self):
        iid = self._swapped()
        self.fake.config["unmonitor_after"] = False
        self.worker.tick(NOON + 61)
        self.assertEqual(self.unmonitored, [])
        self.assertEqual(self.q.get(iid)["unmonitor"], "pending")
