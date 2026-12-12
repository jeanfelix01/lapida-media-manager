import json
import time
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from apptest import webapp  # noqa: E402
except ImportError as exc:  # Flask missing in this interpreter
    raise unittest.SkipTest(f"flask indisponivel: {exc}")

from automation import AutoQueue  # noqa: E402

INI = """[Paths]
work_dir = C:\\work

[Behavior]
platform_target = qsv-fast
skip_tag = -FeliX
sonarr_path_root = /m
local_path_root = Y:\\N

[Automation]
enabled = true
webhook_token = segredo
plex_url = http://plex:32400
plex_token = abcdef123456
"""

DOWNLOAD = {"eventType": "Download", "series": {"id": 7, "title": "Andor", "tvdbId": 393189},
            "episodes": [{"seasonNumber": 2, "episodeNumber": 1}],
            "episodeFile": {"id": 99, "path": "/m/Series/Andor/S02E01-NTb.mkv", "releaseGroup": "NTb"}}


RADARR_DOWNLOAD = {"eventType": "Download",
                   "movie": {"id": 603, "title": "The Matrix", "year": 1999, "tmdbId": 603},
                   "movieFile": {"id": 5, "path": "/m/Filmes/M/The Matrix (1999)/The.Matrix.(1999)-C76.mkv",
                                 "releaseGroup": "C76"}}


class AppAutomationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.ini = d / "config.ini"
        self.ini.write_text(INI, encoding="utf-8")
        self.queue = AutoQueue(d / "auto_queue.json")
        self.queue.load()
        self.patches = [mock.patch.object(webapp, "CONFIG_INI", self.ini),
                        mock.patch.object(webapp, "auto_queue", self.queue)]
        for p in self.patches:
            p.start()
        self.client = webapp.app.test_client()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_queue_shows_which_batch_item_is_running(self):
        from automation import new_item
        items = [new_item(series_id=7, tvdb_id=1, series_title="Pablo", season=1, episode=n, episode_file_id=n,
                          sonarr_path=f"/m/P/S01E0{n}.mkv", local_path=f"Y:\\P\\Pablo.S01E0{n}.mkv",
                          release_group=None, now=0, settle_minutes=0) for n in (1, 2, 3)]
        self.queue.add(items)
        for it in items:
            self.queue.update(it["id"], status="converting", job_id="jx")
        job = {"running": True, "start_time": 1.0,
               "stage": {"stage": "convert", "source": "\\\\Rai\\P\\Pablo.S01E02.mkv"},
               "upload": {"source": "\\\\Rai\\P\\Pablo.S01E01.mkv"}}
        with mock.patch.dict(webapp.jobs, {"jx": job}, clear=True):
            body = self.client.get("/api/auto/queue").get_json()
        fase = {i["episode"]: i["batch_stage"] for i in body["items"]}
        self.assertEqual(fase, {1: "upload", 2: "convert", 3: "waiting"})

    def _one_converting(self, job):
        from automation import new_item
        it = new_item(series_id=7, tvdb_id=1, series_title="Tulsa", season=4, episode=8, episode_file_id=1,
                      sonarr_path="/m/T/T.S04E08.mkv", local_path="Y:\\T\\T.S04E08.mkv",
                      release_group=None, now=0, settle_minutes=0)
        self.queue.add([it])
        self.queue.update(it["id"], status="converting", job_id="jt")
        with mock.patch.dict(webapp.jobs, {"jt": job}, clear=True):
            return self.client.get("/api/auto/queue").get_json()["items"][0]["batch_stage"]

    def test_last_episode_uploading_shows_upload_not_validate(self):
        # the stage slot keeps "validate" while the same file uploads in the background (Tulsa King 2026-12-11)
        job = {"running": True, "start_time": 1.0,
               "stage": {"stage": "validate", "source": "\\\\Rai\\T\\T.S04E08.mkv", "at": 100.0},
               "upload": {"stage": "upload", "source": "\\\\Rai\\T\\T.S04E08.mkv", "at": 108.0}}
        self.assertEqual(self._one_converting(job), "upload")

    def test_finished_job_shows_finishing(self):
        job = {"running": False, "start_time": 1.0,
               "stage": {"stage": "validate", "source": "\\\\Rai\\T\\T.S04E08.mkv", "at": 100.0}}
        self.assertEqual(self._one_converting(job), "finishing")

    def test_queue_numbers_items_in_processing_order(self):
        from automation import new_item
        items = [new_item(series_id=n, tvdb_id=1, series_title="S", season=1, episode=1, episode_file_id=n,
                          sonarr_path=f"/m/S{n}.mkv", local_path=f"Y:\\S{n}.mkv", release_group=None,
                          now=100 + n, settle_minutes=0) for n in (1, 2, 3)]
        self.queue.add(items)
        self.queue.update(items[2]["id"], status="converting", job_id="zz")
        self.queue.update(items[1]["id"], status="done")
        body = self.client.get("/api/auto/queue").get_json()
        pos = {i["series_id"]: i.get("position") for i in body["items"]}
        self.assertEqual(pos, {3: 1, 1: 2, 2: None})

    def test_wrong_token_403(self):
        r = self.client.post("/api/auto/sonarr?token=errado", json=DOWNLOAD)
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.queue.all(), [])

    def test_test_event_ok_without_queue(self):
        r = self.client.post("/api/auto/sonarr?token=segredo", json={"eventType": "Test"})
        self.assertEqual((r.status_code, r.get_json()["queued"]), (200, 0))

    def test_download_enqueued_and_mapped(self):
        r = self.client.post("/api/auto/sonarr?token=segredo", json=DOWNLOAD)
        self.assertEqual((r.status_code, r.get_json()["queued"]), (200, 1))
        data = json.loads((Path(self.tmp.name) / "auto_queue.json").read_text(encoding="utf-8"))
        item = data["items"][0]
        self.assertEqual(item["local_path"].replace("\\", "/"), "Y:/N/Series/Andor/S02E01-NTb.mkv")
        self.assertEqual(item["available_at"] - item["created_at"], 0)

    def test_config_masks_secrets_and_keeps_them_on_save(self):
        cfg = self.client.get("/api/auto/config").get_json()
        self.assertNotIn("abcdef123456", json.dumps(cfg))
        self.assertTrue(cfg["plex_token"].endswith("3456"))
        self.assertIn("token=segredo", cfg["webhook_url"])
        r = self.client.post("/api/auto/config", json={"plex_token": cfg["plex_token"], "window_start": "01:00"})
        self.assertEqual(r.status_code, 200)
        saved = webapp.read_automation_config()
        self.assertEqual((saved["plex_token"], saved["window_start"]), ("abcdef123456", "01:00"))

    def test_pause(self):
        self.client.post("/api/auto/pause", json={"paused": True})
        self.assertTrue(webapp.read_automation_config()["paused"])
        q = self.client.get("/api/auto/queue").get_json()
        self.assertTrue(q["paused"])

    def test_retry_and_remove(self):
        self.client.post("/api/auto/sonarr?token=segredo", json=DOWNLOAD)
        iid = self.queue.all()[0]["id"]
        self.queue.update(iid, status="failed", attempts=2)
        self.client.post(f"/api/auto/queue/{iid}/retry")
        it = self.queue.get(iid)
        self.assertEqual((it["status"], it["attempts"]), ("pending", 0))
        self.client.post(f"/api/auto/queue/{iid}/remove")
        self.assertIsNone(self.queue.get(iid))

    def test_reconvert_action_and_file_entry(self):
        self.client.post("/api/auto/sonarr?token=segredo", json=DOWNLOAD)
        iid = self.queue.all()[0]["id"]
        self.queue.update(iid, status="done", output="Y:\\x-FeliX.mkv")
        self.assertEqual(self.client.post(f"/api/auto/queue/{iid}/reconvert").status_code, 200)
        it = self.queue.get(iid)
        self.assertEqual((it["status"], it["reconvert"], it["output"]), ("pending", True, None))
        entry = webapp._auto_file_entry(it, {"rclone_local_root": "", "rclone_remote": ""})
        self.assertEqual(entry, {"path": it["local_path"], "reconvert": True})
        self.assertEqual(webapp._auto_file_entry(dict(it, reconvert=None), {}), it["local_path"])

    def test_queue_lists_old_active_items_beyond_300(self):
        from automation import new_item
        old = new_item(series_id=1, tvdb_id=1, series_title="Velha", season=1, episode=1, episode_file_id=1,
                       sonarr_path="/m/v.mkv", local_path="Y:\\v.mkv", release_group=None, now=1, settle_minutes=0)
        recent = [dict(new_item(series_id=2, tvdb_id=2, series_title="N", season=1, episode=n, episode_file_id=n,
                                sonarr_path=f"/m/n{n}.mkv", local_path=f"Y:\\n{n}.mkv", release_group=None,
                                now=1000 + n, settle_minutes=0), status="done") for n in range(310)]
        self.queue.add([old] + recent)
        ids = [i["id"] for i in self.client.get("/api/auto/queue").get_json()["items"]]
        self.assertIn(old["id"], ids)
        self.assertEqual(len(ids), 301)

    def test_prioritize(self):
        self.client.post("/api/auto/sonarr?token=segredo", json=DOWNLOAD)
        iid = self.queue.all()[0]["id"]
        self.queue.update(iid, available_at=time.time() + 600)
        r = self.client.post(f"/api/auto/queue/{iid}/prioritize")
        self.assertEqual(r.status_code, 200)
        it = self.queue.get(iid)
        self.assertTrue(it["priority_at"])
        self.assertLessEqual(it["available_at"], time.time())
        self.client.post(f"/api/auto/queue/{iid}/unprioritize")
        self.assertIsNone(self.queue.get(iid).get("priority_at"))
        self.queue.update(iid, status="done")
        self.assertEqual(self.client.post(f"/api/auto/queue/{iid}/prioritize").status_code, 409)

    def test_manual_save_keeps_sonarr(self):
        self.ini.write_text(INI.replace("platform_target = qsv-fast", "platform_target = qsv-fast\nsonarr_apikey = K"), encoding="utf-8")
        r = self.client.post("/api/config", json={"origin_path": "Y:\\x"})
        self.assertEqual(r.status_code, 200)
        cfg = webapp.read_config()
        self.assertEqual((cfg["sonarr_apikey"], cfg["sonarr_path_root"], cfg["origin_path"]), ("K", "/m", "Y:\\x"))
        self.assertEqual(webapp.read_automation_config()["plex_token"], "abcdef123456")

    def test_auto_job_never_deletes_original(self):
        item = {"local_path": "Y:\\N\\a.mkv", "tvdb_id": 5}
        with mock.patch.object(webapp, "_start_job", return_value="j") as start:
            self.assertEqual(webapp._auto_start_job(item, "audio"), "j")
        cmd = start.call_args[0][0]
        self.assertIn("--no-delete-original", cmd)
        self.assertIn("--mode=audio", cmd)
        self.assertIn("--tvdbid=5", cmd)
        self.assertIn("--platform-target=qsv-fast", cmd)
        self.assertTrue(any(c.startswith("--file-list=") for c in cmd))
        Path(next(c for c in cmd if c.startswith("--file-list="))[len("--file-list="):]).unlink(missing_ok=True)

    def test_auto_job_passes_rclone_source(self):
        item = {"local_path": "Y:\\N\\a.mkv", "tvdb_id": 5, "rclone_src": "gd:N/a.mkv"}
        with mock.patch.object(webapp, "_start_job", return_value="j") as start:
            webapp._auto_start_job(item, "full")
        cmd = start.call_args[0][0]
        lst = Path(next(c for c in cmd if c.startswith("--file-list="))[len("--file-list="):])
        self.assertEqual(json.loads(lst.read_text(encoding="utf-8")), [{"path": "Y:\\N\\a.mkv", "rclone": "gd:N/a.mkv"}])
        lst.unlink(missing_ok=True)

    def test_auto_job_batch_writes_all_files(self):
        items = [{"local_path": "Y:\\N\\a.mkv", "tvdb_id": 5},
                 {"local_path": "Y:\\N\\b.mkv", "tvdb_id": 5, "rclone_src": "gd:N/b.mkv"}]
        with mock.patch.object(webapp, "_start_job", return_value="j") as start:
            self.assertEqual(webapp._auto_start_job(items, "full"), "j")
        cmd = start.call_args[0][0]
        self.assertIn("--tvdbid=5", cmd)
        lst = Path(next(c for c in cmd if c.startswith("--file-list="))[len("--file-list="):])
        self.assertEqual(json.loads(lst.read_text(encoding="utf-8")),
                         ["Y:\\N\\a.mkv", {"path": "Y:\\N\\b.mkv", "rclone": "gd:N/b.mkv"}])
        lst.unlink(missing_ok=True)

    def test_auto_job_maps_visible_files_to_rclone(self):
        # visible on the mount too: the runner uploads via rclone when the mount cannot take the result
        real = webapp.read_automation_config
        cfg = lambda: dict(real(), rclone_local_root="Y:\\N", rclone_remote="gd:")  # noqa: E731
        items = [{"local_path": "Y:\\N\\S\\a.mkv", "tvdb_id": 5},
                 {"local_path": "Z:\\fora\\b.mkv", "tvdb_id": 5}]
        with mock.patch.object(webapp, "read_automation_config", cfg), \
                mock.patch.object(webapp, "_start_job", return_value="j") as start:
            webapp._auto_start_job(items, "full")
        cmd = start.call_args[0][0]
        lst = Path(next(c for c in cmd if c.startswith("--file-list="))[len("--file-list="):])
        self.assertEqual(json.loads(lst.read_text(encoding="utf-8")),
                         [{"path": "Y:\\N\\S\\a.mkv", "rclone": "gd:S/a.mkv"}, "Z:\\fora\\b.mkv"])
        lst.unlink(missing_ok=True)

    def test_analyze_sample_uses_real_size(self):
        target = {"video_codecs": ["h264"], "max_bitrate": 2500, "audio_codecs": ["aac"],
                  "audio_langs": ["por", "eng"], "max_channels": 2, "sub_langs": ["por"], "sub_codecs": ["srt"]}
        probe = {"format": {"duration": "1320.0", "bit_rate": "200000"},
                 "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
                             {"codec_type": "audio", "codec_name": "eac3", "channels": 6, "tags": {"language": "por"}},
                             {"codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "por"}}]}
        with tempfile.TemporaryDirectory() as d:
            sample = Path(d) / "Simpsons.S38E08-SiGLA.mkv"
            sample.write_bytes(b"head")
            real = 746_000_000
            with mock.patch.object(webapp, "_run_ffprobe", return_value=probe):
                small = webapp._analyze_file(sample, target, 1500, size_override=real)
                big = webapp._analyze_file(sample, target, 500, size_override=real)
        self.assertEqual(small["size_bytes"], real)
        self.assertEqual(small["video"]["bitrate"], int(real * 8 / 1320 / 1000))
        self.assertEqual(small["recommended_mode"], "audio")  # below min size: video kept
        self.assertEqual(big["recommended_mode"], "video+audio")  # 4.5 Mbps > 2500 kbps; pt sub ok

    def test_radarr_webhook_requires_token(self):
        r = self.client.post("/api/auto/radarr", json=RADARR_DOWNLOAD)
        self.assertEqual(r.status_code, 403)

    def test_radarr_webhook_disabled(self):
        r = self.client.post("/api/auto/radarr?token=segredo", json=RADARR_DOWNLOAD)
        self.assertEqual(r.get_json(), {"queued": 0, "disabled": True})
        self.assertEqual(self.queue.all(), [])

    def test_radarr_webhook_test_event(self):
        r = self.client.post("/api/auto/radarr?token=segredo", json={"eventType": "Test"})
        self.assertEqual(r.get_json()["test"], True)

    def test_radarr_webhook_queues_movie(self):
        webapp.write_automation_config({"radarr_enabled": True})
        r = self.client.post("/api/auto/radarr", json=RADARR_DOWNLOAD, auth=("radarr", "segredo"))
        self.assertEqual(r.get_json()["queued"], 1)
        it = self.queue.all()[0]
        self.assertEqual((it["kind"], it["movie_id"], it["title"]), ("movie", 603, "The Matrix"))
        self.assertEqual(it["local_path"].replace("\\", "/"), "Y:/N/Filmes/M/The Matrix (1999)/The.Matrix.(1999)-C76.mkv")

    def test_auto_movie_job_cmd(self):
        item = {"kind": "movie", "local_path": "Y:\\N\\m.mkv", "tmdb_id": 603, "title": "The Matrix", "year": 1999}
        with mock.patch.object(webapp, "_start_job", return_value="j") as start:
            self.assertEqual(webapp._auto_start_job([item], "audio"), "j")
        cmd = start.call_args[0][0]
        for arg in ("--media=movie", "--tmdbid=603", "--movie-title=The Matrix", "--movie-year=1999", "--mode=audio"):
            self.assertIn(arg, cmd)
        self.assertFalse(any(c.startswith("--tvdbid") for c in cmd))
        Path(next(c for c in cmd if c.startswith("--file-list="))[len("--file-list="):]).unlink(missing_ok=True)

    def test_record_episode_ignores_movies(self):
        """Movies are stored in job_files but stay out of the series panel."""
        import store as store_mod
        db = store_mod.Store(Path(self.tmp.name) / "s.db")
        with mock.patch.object(webapp, "store", db):
            webapp._record_episode({"kind": "movie", "series": "The Matrix", "season": 0, "episode": 0,
                                    "status": "success", "output": "x"})
            self.assertEqual(webapp._series_payload()["series_count"], 0)
        db.close()

    def test_radarr_settings(self):
        r = self.client.post("/api/settings/group/automation", json={"radarr_enabled": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(webapp.read_automation_config()["radarr_enabled"])
        self.assertEqual(webapp.read_automation_config()["radarr_last_history_id"], 0)
        hook = self.client.get("/api/settings").get_json()["webhook"]
        self.assertTrue(hook["radarr_url"].endswith("/api/auto/radarr"))

    def test_radarr_request_requires_config(self):
        with self.assertRaises(ValueError):
            webapp._auto_radarr_request("system/status")

    def test_rclone_settings_in_automation_group(self):
        r = self.client.post("/api/settings/group/automation",
                             json={"rclone_remote": "netfelix:", "rclone_local_root": "Y:\\NetFelix"})
        self.assertEqual(r.status_code, 200, r.get_json())
        cfg = webapp._auto_worker_config()
        self.assertEqual((cfg["rclone_remote"], cfg["rclone_local_root"]), ("netfelix:", "Y:\\NetFelix"))


class ManualUnmonitorTests(unittest.TestCase):
    """Manual runs with delete_original also get unmonitored after the swap."""

    setUp = AppAutomationTests.setUp
    tearDown = AppAutomationTests.tearDown

    def _sonarr(self, path, params=None, method="GET", body=None):
        self.calls.append((path, method, body))
        if path == "series":
            return [{"id": 7, "title": "Andor", "tvdbId": 393189, "path": "/m/Series/Andor"}]
        return None

    def test_manual_event_queues_unmonitor(self):
        self.calls = []
        event = {"series": "Andor", "season": 2, "episode": 1, "status": "success",
                 "source": "Y:\\N\\Series\\Andor\\S02E01-NTb.mkv",
                 "output": "Y:\\N\\Series\\Andor\\Andor.S02E01.1080p-FeliX.mkv"}
        with mock.patch.object(webapp, "_auto_sonarr_request", self._sonarr):
            webapp._queue_manual_unmonitor(event)
        items = self.queue.all()
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual((it["status"], it["unmonitor"], it["series_id"], it["season"], it["episode"]),
                         ("done", "pending", 7, 2, 1))
        self.assertEqual(it["source"], "manual")
        self.assertIn(("command", "POST", {"name": "RescanSeries", "seriesId": 7}), self.calls)

    def test_manual_event_unknown_path_only_logs(self):
        self.calls = []
        event = {"series": "X", "season": 1, "episode": 1, "status": "success",
                 "source": "Z:\\outro\\X.S01E01.mkv", "output": "Z:\\outro\\X.S01E01-FeliX.mkv"}
        with mock.patch.object(webapp, "_auto_sonarr_request", self._sonarr):
            webapp._queue_manual_unmonitor(event)
        self.assertEqual(self.queue.all(), [])

    def test_manual_movie_event(self):
        self.calls = []

        def radarr(path, params=None, method="GET", body=None):
            self.calls.append((path, method, body))
            return [{"id": 603, "title": "The Matrix", "year": 1999, "tmdbId": 603,
                     "path": "/m/Filmes/M/The Matrix (1999)"}] if path == "movie" else None
        event = {"kind": "movie", "title": "The Matrix", "year": "1999", "status": "success",
                 "source": "Y:\\N\\Filmes\\M\\The Matrix (1999)\\m.mkv",
                 "output": "Y:\\N\\Filmes\\M\\The Matrix (1999)\\The.Matrix.(1999)-FeliX.mkv"}
        with mock.patch.object(webapp, "_auto_radarr_request", radarr):
            webapp._queue_manual_unmonitor(event)
        it = self.queue.all()[0]
        self.assertEqual((it["kind"], it["movie_id"], it["unmonitor"]), ("movie", 603, "pending"))

    def test_unmonitor_dispatch_episode(self):
        item = {"series_id": 7, "season": 2, "episode": 1, "output": "Y:\\N\\Andor.S02E01-FeliX.mkv"}
        with mock.patch.object(webapp, "unmonitor_episode", return_value="done") as ue, \
                mock.patch.object(webapp, "read_config", return_value={"skip_tag": "-FeliX"}):
            self.assertEqual(webapp._auto_unmonitor(item), "done")
        ue.assert_called_once_with(webapp._auto_sonarr_request, 7, 2, 1, "Andor.S02E01-FeliX.mkv", tag="-FeliX")

    def test_own_tag_always_ignored_group(self):
        with mock.patch.object(webapp, "read_config", return_value={"skip_tag": "-MinhaTag"}):
            self.assertEqual(webapp._auto_skip_groups({"skip_groups": "FLiX"}), ["FLiX", "MinhaTag"])
            self.assertEqual(webapp._auto_skip_groups({"skip_groups": "minhatag"}), ["minhatag"])
        with mock.patch.object(webapp, "read_config", return_value={"skip_tag": ""}):
            self.assertEqual(webapp._auto_skip_groups({"skip_groups": ""}), [])

    def test_job_hook_only_for_manual_delete_jobs(self):
        ev = {"status": "success", "output": "x"}
        with mock.patch.object(webapp, "_queue_manual_unmonitor") as q:
            t = webapp._on_series_event({"manual_unmonitor": True}, ev)
            t.join()
            self.assertIsNone(webapp._on_series_event({}, ev))
        q.assert_called_once_with(ev)

    def test_unmonitor_setting_in_automation_group(self):
        keys = [f.key for f in webapp.settings_store.GROUPS["automation"]]
        self.assertIn("unmonitor_after", keys)

    def test_manual_unc_output_resolved_by_tvdb_id(self):
        """The runner reports resolved (UNC) paths on Windows, not Y:."""
        self.calls = []

        def sonarr(path, params=None, method="GET", body=None):
            self.calls.append((path, method, body))
            if path == "series" and params == {"tvdbId": "393189"}:
                return [{"id": 7, "title": "Andor", "tvdbId": 393189, "path": "/m/Series/Andor"}]
            return [] if path == "series" else None
        event = {"series": "Andor", "season": 2, "episode": 1, "status": "success", "tvdb_id": "393189",
                 "source": "\\\\RaiDrive-X\\N\\Series\\Andor\\S02E01-NTb.mkv",
                 "output": "\\\\RaiDrive-X\\N\\Series\\Andor\\Andor.S02E01-FeliX.mkv"}
        with mock.patch.object(webapp, "_auto_sonarr_request", sonarr):
            webapp._queue_manual_unmonitor(event)
        self.assertEqual(self.queue.all()[0]["series_id"], 7)

    def test_manual_respects_toggle(self):
        self.ini.write_text(self.ini.read_text(encoding="utf-8") + "unmonitor_after = false\n", encoding="utf-8")
        with mock.patch.object(webapp, "_auto_sonarr_request") as req:
            webapp._queue_manual_unmonitor({"status": "success", "output": "Y:\\N\\x-FeliX.mkv", "tvdb_id": "1"})
        req.assert_not_called()

    def test_manual_unmonitor_only_for_cloud_runs(self):
        """Local mode writes to a convertidos folder: Sonarr never sees the new file."""
        self.assertTrue(webapp._manual_unmonitor_wanted({"delete_original": True, "origin_path": "Y:\\N\\Andor"}))
        self.assertFalse(webapp._manual_unmonitor_wanted({"delete_original": True, "origin_path": ""}))
        self.assertFalse(webapp._manual_unmonitor_wanted({"delete_original": False, "origin_path": "Y:\\x"}))
        self.assertTrue(webapp._manual_unmonitor_wanted({"delete_original": True, "file_list": "a.json"}))

    def test_unmonitor_default_on(self):
        self.assertIs(webapp.read_automation_config()["unmonitor_after"], True)


if __name__ == "__main__":
    unittest.main()
