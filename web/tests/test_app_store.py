import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from apptest import webapp  # noqa: E402
except ImportError as exc:
    raise unittest.SkipTest(f"flask indisponivel: {exc}")

from store import Store  # noqa: E402


def job(start, running=False):
    return {"running": running, "exit_code": 0, "cmd": ["x"], "start_time": start, "end_time": start + 1,
            "history": [{"seq": 1, "type": "log", "text": f"job {start}"}], "next_seq": 2,
            "series_events": [], "queue": None}


class StoreAppBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.db")
        self.patches = [mock.patch.object(webapp, "store", self.store), mock.patch.object(webapp, "jobs", {})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.store.close()
        self.tmp.cleanup()


class JobsStoreTests(StoreAppBase):
    def test_save_and_load_roundtrip(self):
        webapp.jobs["a"] = job(100)
        webapp._save_jobs()
        loaded = webapp._load_jobs()
        self.assertEqual(loaded["a"]["history"], [{"seq": 1, "type": "log", "text": "job 100"}])

    def test_restore_marks_not_running(self):
        webapp.jobs["a"] = job(100, running=True)
        webapp._save_jobs()
        webapp.jobs.clear()
        webapp._restore_jobs(webapp._load_jobs())
        self.assertFalse(webapp.jobs["a"]["running"])
        self.assertIsNone(webapp.jobs["a"]["queue"])
        self.assertEqual(webapp.jobs["a"]["next_seq"], 2)

    def test_old_jobs_kept_in_db(self):
        for i in range(25):
            webapp.jobs[f"j{i}"] = job(i)
            webapp._save_jobs()
            if len(webapp.jobs) > webapp.MAX_JOBS:
                oldest = min(webapp.jobs, key=lambda k: webapp.jobs[k]["start_time"])
                webapp.jobs.pop(oldest)
        self.assertEqual(self.store.query("SELECT COUNT(*) AS n FROM jobs")[0]["n"], 25)
        self.assertEqual(len(webapp._load_jobs()), 20)

    def test_jobs_table_pruned(self):
        for i in range(webapp.MAX_DB_JOBS + 5):
            with self.store.write() as c:
                c.execute("INSERT INTO jobs(job_id, start_time, data) VALUES (?, ?, '{}')", (f"old{i}", i))
        webapp.jobs["new"] = job(10**6)
        webapp._save_jobs()
        n = self.store.query("SELECT COUNT(*) AS n FROM jobs")[0]["n"]
        self.assertEqual(n, webapp.MAX_DB_JOBS)
        self.assertTrue(self.store.query("SELECT 1 FROM jobs WHERE job_id='new'"))


def ev(ep, status="success", orig=10, enc=4, **kw):
    base = {"series": "Andor", "season": 1, "episode": ep, "status": status, "original_bytes": orig,
            "encoded_bytes": enc if status == "success" else 0, "source": f"s{ep}", "output": f"o{ep}" if status == "success" else None,
            "encoded_at": 1000 + ep, "tvdb_id": None, "error": "x" if status == "failed" else None}
    base.update(kw)
    return base


class JobFilesTests(StoreAppBase):
    def test_payload_matches_old_rules(self):
        webapp._record_episode(ev(1, orig=10, enc=4))
        webapp._record_episode(ev(2, "failed"))
        webapp._record_episode(ev(2, orig=10, enc=5))
        p = webapp._series_payload()
        andor = p["series"][0]
        self.assertEqual((andor["encoded_episodes"], andor["failed_episodes"]), (2, 0))
        self.assertEqual((p["total_original_bytes"], p["total_encoded_bytes"], p["saved_bytes"]), (20, 9, 11))
        self.assertEqual((p["series_count"], p["episode_count"], p["last_series_name"]), (1, 2, "Andor"))

    def test_failure_listed_until_success(self):
        webapp._record_episode(ev(3, "failed"))
        andor = webapp._series_payload()["series"][0]
        self.assertEqual((andor["failed_episodes"], andor["failed_episode_numbers"]), (1, ["S01E03"]))

    def test_reconversion_counts_latest_only(self):
        webapp._record_episode(ev(1, orig=10, enc=4))
        webapp._record_episode(ev(1, orig=10, enc=3, encoded_at=2000))
        self.assertEqual(webapp._series_payload()["total_encoded_bytes"], 3)

    def test_movie_recorded_but_not_in_series_payload(self):
        webapp._record_episode({"kind": "movie", "title": "The Matrix", "year": "1999", "status": "success",
                                "original_bytes": 9, "encoded_bytes": 3, "output": "m"})
        self.assertEqual(self.store.query("SELECT COUNT(*) AS n FROM job_files")[0]["n"], 1)
        self.assertEqual(webapp._series_payload()["series_count"], 0)

    def test_job_files_keep_timings_mode_validation(self):
        webapp._record_episode(ev(1, timings={"convert": 7}, mode="audio", validation={"ok": True}), job_id="j9")
        row = self.store.query("SELECT * FROM job_files")[0]
        self.assertEqual((row["job_id"], row["mode"], row["timings"], row["validation"]),
                         ("j9", "audio", '{"convert": 7}', '{"ok": true}'))

    def test_total_episodes_kept_in_meta(self):
        webapp._record_episode(ev(1, total_episodes=8))
        andor = webapp._series_payload()["series"][0]
        self.assertEqual((andor["total_episodes"], andor["remaining_episodes"]), (8, 7))


class MigratedPayloadTests(unittest.TestCase):
    def test_payload_equal_before_after(self):
        import json
        import shutil
        from datetime import date
        from store import open_store
        fixtures = Path(__file__).resolve().parent / "fixtures"
        old = json.loads((fixtures / "series.json").read_text(encoding="utf-8"))["series"]
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(fixtures / "series.json", Path(d) / "series.json")
            db = open_store(Path(d), date(2026, 12, 2))
            with mock.patch.object(webapp, "store", db):
                payload = webapp._series_payload()
            db.close()
        self.assertEqual(payload["series_count"], len(old))
        self.assertEqual(payload["total_original_bytes"], sum(v.get("original_bytes", 0) for v in old.values()))
        self.assertEqual(payload["total_encoded_bytes"], sum(v.get("encoded_bytes", 0) for v in old.values()))
        got = {i["name"]: (i["encoded_episodes"], i["failed_episodes"], i.get("total_episodes")) for i in payload["series"]}
        want = {v["name"]: (len(v.get("episodes", {})), len(v.get("failures", {})), v.get("total_episodes"))
                for v in old.values()}
        self.assertEqual(got, want)


class WiringTests(StoreAppBase):
    def test_history_id_falls_back_to_config(self):
        ini = Path(self.tmp.name) / "config.ini"
        ini.write_text("[Automation]\nlast_history_id = 77\n", encoding="utf-8")
        with mock.patch.object(webapp, "CONFIG_INI", ini):
            self.assertEqual(webapp.history_id("last_history_id"), 77)
            webapp.save_history_id("last_history_id", 80)
            self.assertEqual(webapp.history_id("last_history_id"), 80)
            self.assertEqual(webapp._auto_worker_config()["last_history_id"], 80)
        self.assertIn("last_history_id = 77", ini.read_text(encoding="utf-8"))

    def test_init_store_exits_on_failure(self):
        with mock.patch.object(webapp, "open_store", side_effect=RuntimeError("corrompido")):
            with self.assertRaises(SystemExit) as ctx:
                webapp.init_store(Path(self.tmp.name))
        self.assertEqual(ctx.exception.code, 3)

    def test_init_store_wires_queue_and_jobs(self):
        from queue_db import DbAutoQueue
        web = Path(self.tmp.name) / "web"
        web.mkdir()
        with mock.patch.object(webapp, "auto_queue", None):
            st = webapp.init_store(web)
            self.assertIs(webapp.store, st)
            self.assertIsInstance(webapp.auto_queue, DbAutoQueue)
            webapp.auto_queue.add([{"id": "a", "local_path": "Y:/a.mkv", "season": 1, "episode": 1,
                                    "series_id": 1, "status": "pending"}])
            resp = webapp.app.test_client().get("/api/auto/queue").get_json()
            self.assertIn("a", str(resp))
            st.close()


class StageTests(StoreAppBase):
    def test_parse_marker_stage(self):
        msg = webapp._parse_marker('MM_STAGE {"stage": "upload", "source": "Y:/a.mkv"}')
        at = msg.pop("at")
        self.assertIsInstance(at, float)  # replayed SSE history keeps the real start time of the stage
        self.assertEqual(msg, {"type": "stage", "stage": "upload", "source": "Y:/a.mkv"})
        self.assertEqual(webapp._parse_marker("MM_STAGE {quebrado")["type"], "error")
        self.assertIsNone(webapp._parse_marker("linha comum"))
        self.assertEqual(webapp._parse_marker('MM_JOB_TOTAL {"total": 3}'), {"type": "job_total", "total": 3})

    def test_stage_message_updates_job_and_public_views(self):
        webapp.jobs["j"] = j = job(100, running=True)
        j["job_id"] = "j"
        webapp._track_message(j, {"type": "stage", "stage": "convert", "source": "Y:/a.mkv"}, "j")
        self.assertEqual((j["stage"]["stage"], j["stage"]["source"]), ("convert", "Y:/a.mkv"))
        self.assertIsInstance(j["stage"]["at"], float)
        client = webapp.app.test_client()
        self.assertEqual(client.get("/api/active-job").get_json()["stage"]["stage"], "convert")
        self.assertEqual(client.get("/api/job/j").get_json()["stage"]["stage"], "convert")


    def test_upload_stage_runs_in_parallel(self):
        # the background upload of ep1 must not hide that ep2 is converting
        webapp.jobs["j"] = j = job(100, running=True)
        j["job_id"] = "j"
        with mock.patch.object(webapp, "_record_episode"), mock.patch.object(webapp, "_on_series_event"):
            webapp._track_message(j, {"type": "stage", "stage": "convert", "source": "Y:/ep2.mkv"}, "j")
            webapp._track_message(j, {"type": "stage", "stage": "upload", "source": "Y:/ep1.mkv"}, "j")
            self.assertEqual(j["stage"]["stage"], "convert")
            self.assertEqual(j["upload"]["source"], "Y:/ep1.mkv")
            self.assertEqual(webapp.app.test_client().get("/api/active-job").get_json()["upload"]["source"], "Y:/ep1.mkv")
            webapp._track_message(j, {"type": "series_event", "data": {"source": "Y:/ep1.mkv", "status": "success"}}, "j")
            self.assertIsNone(j.get("upload"))

DAY = 86400


class OverviewHistoryTests(StoreAppBase):
    def setUp(self):
        super().setUp()
        self.ini = Path(self.tmp.name) / "config.ini"
        self.ini.write_text("[Automation]\nenabled = true\n", encoding="utf-8")
        from queue_db import DbAutoQueue
        self.queue = DbAutoQueue(self.store)
        for p in (mock.patch.object(webapp, "CONFIG_INI", self.ini), mock.patch.object(webapp, "auto_queue", self.queue)):
            p.start()
            self.patches.append(p)
        self.client = webapp.app.test_client()
        self.now = 1_800_000_000.0

    def row(self, ep, status="success", orig=10, enc=4, age_days=1, mode="full", kind="episode", series="Andor",
            timings=None, tmdb=None, title=None, source=None, season=1):
        with self.store.write() as c:
            c.execute("INSERT INTO job_files(kind, series_key, series, season, episode, title, tmdb_id, status, error,"
                      " mode, source, original_bytes, encoded_bytes, encoded_at, timings, validation)"
                      " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (kind, series.lower(), series, season, ep, title, tmdb, status, "boom" if status == "failed" else None,
                       mode, source or f"/m/{series}/{ep}.mkv", orig, enc, self.now - age_days * DAY,
                       json.dumps(timings) if timings else None, '{"ok": true}' if status == "success" else None))

    def overview(self):
        with mock.patch.object(webapp.time, "time", return_value=self.now):
            return self.client.get("/api/overview").get_json()

    def test_overview_kpis(self):
        self.row(1, age_days=60)                       # old: counts in total only
        self.row(2, age_days=2)
        self.row(2, orig=10, enc=6, age_days=1)        # reconversion of ep 2: only the latest counts
        self.row(3, status="failed", age_days=3)
        self.row(4, status="failed", age_days=45)      # old failure
        self.row(0, kind="movie", tmdb="603", title="Matrix", orig=20, enc=5, age_days=5, source="/m/F/M.mkv")
        self.queue.add([{"id": "q1", "local_path": "a", "status": "pending", "series_id": 1, "season": 1, "episode": 1},
                        {"id": "q2", "local_path": "b", "status": "done", "series_id": 1, "season": 1, "episode": 2}])
        k = self.overview()["kpis"]
        self.assertEqual(k["saved_bytes"], 6 + 4 + 15)
        self.assertEqual(k["saved_bytes_30d"], 4 + 15)
        self.assertEqual((k["converted"], k["converted_30d"], k["failures_30d"], k["queue"]), (3, 2, 1, 1))

    def test_overview_has_server_time(self):
        self.assertIsInstance(self.overview()["server_time"], float)

    def test_saved_counts_chained_conversions(self):
        # full 10→4, later legendas on the converted file 4→3: both savings are real
        self.row(5, orig=10, enc=4, age_days=3, mode="full")
        self.row(5, orig=4, enc=3, age_days=1, mode="legendas")
        k = self.overview()["kpis"]
        self.assertEqual((k["saved_bytes"], k["converted"]), (7, 1))

    def test_saved_same_input_counted_once(self):
        self.row(5, orig=10, enc=4, age_days=3)
        self.row(5, orig=10, enc=5, age_days=1)
        self.assertEqual(self.overview()["kpis"]["saved_bytes"], 5)

    def test_s00e00_events_do_not_collapse(self):
        # the runner could not parse season/episode: each file is its own conversion
        self.row(0, season=0, source="/m/Andor/a.mkv")
        self.row(0, season=0, source="/m/Andor/b.mkv")
        k = self.overview()["kpis"]
        self.assertEqual((k["converted"], k["saved_bytes"]), (2, 12))

    def test_overview_by_tool(self):
        self.row(1, orig=10, enc=4)
        self.row(2, orig=10, enc=6, age_days=40)
        self.row(0, kind="movie", tmdb="603", title="Matrix", orig=20, enc=5, source="/m/F/M.mkv")
        by = self.overview()["kpis"]["by_tool"]
        self.assertEqual(by["sonarr"], {"saved_bytes": 10, "saved_bytes_30d": 6, "converted": 2})
        self.assertEqual(by["radarr"], {"saved_bytes": 15, "saved_bytes_30d": 15, "converted": 1})

    def test_overview_worker_state(self):
        self.assertEqual(self.overview()["worker"]["state"], "ativo")
        self.ini.write_text("[Automation]\nenabled = true\npaused = true\n", encoding="utf-8")
        self.assertEqual(self.overview()["worker"]["state"], "pausado")
        self.ini.write_text("[Automation]\nenabled = false\n", encoding="utf-8")
        self.assertEqual(self.overview()["worker"]["state"], "desligado")
        from datetime import datetime
        hour = datetime.fromtimestamp(self.now).hour
        start, end = f"{(hour + 2) % 24:02d}:00", f"{(hour + 3) % 24:02d}:00"
        self.ini.write_text(f"[Automation]\nenabled = true\nwindow_start = {start}\nwindow_end = {end}\n",
                            encoding="utf-8")
        worker = self.overview()["worker"]
        self.assertEqual((worker["state"], worker["window"]), ("fora da janela", f"{start}–{end}"))

    def test_overview_has_instance_and_active_job(self):
        data = self.overview()
        self.assertEqual(data["instance"], webapp.instance_name())
        self.assertEqual(data["active_job"], {"found": False})

    def test_history_paging_and_filters(self):
        for ep in range(1, 61):
            self.row(ep, age_days=100 - ep, status="failed" if ep % 10 == 5 else "success",
                     timings={"convert": ep})
        self.row(0, kind="movie", tmdb="603", title="Matrix", age_days=0.5, source="/m/F/Matrix.mkv", series="Matrix")
        data = self.client.get("/api/history?page=2&per_page=50").get_json()
        self.assertEqual((data["total"], data["page"], data["per_page"], len(data["items"])), (61, 2, 50, 11))
        first = self.client.get("/api/history?per_page=2").get_json()["items"]
        self.assertEqual(first[0]["title"], "Matrix")
        self.assertEqual(first[1]["timings"], {"convert": 60})
        self.assertEqual(first[1]["validation"], {"ok": True})
        self.assertEqual(self.client.get("/api/history?kind=movie").get_json()["total"], 1)
        self.assertEqual(self.client.get("/api/history?status=failed").get_json()["total"], 6)
        self.assertEqual(self.client.get("/api/history?q=matrix").get_json()["total"], 1)
        self.assertEqual(self.client.get("/api/history?q=ANDOR").get_json()["total"], 60)
        self.assertEqual(self.client.get("/api/history?per_page=9999").get_json()["per_page"], 200)

    def test_history_search_ignores_accents_and_case(self):
        self.row(6, series="Avisa Lá que Eu Vou")
        self.row(7, series="Andor")
        for q in ("lá", "LA", "avisa la"):
            self.assertEqual(self.client.get("/api/history", query_string={"q": q}).get_json()["total"], 1, q)
        self.assertEqual(self.client.get("/api/history", query_string={"q": "%"}).get_json()["total"], 0)
        self.assertEqual(self.client.get("/api/history", query_string={"q": "_"}).get_json()["total"], 0)

    def test_history_stats_by_mode(self):
        self.row(1, mode="full", timings={"download": 10, "convert": 100, "validate": 5, "upload": 5})
        self.row(2, mode="full", timings={"convert": 200})
        self.row(3, mode="audio", timings={"convert": 20}, orig=10, enc=9)
        self.row(4, mode="audio", status="failed")
        self.row(5, mode="video", age_days=90, timings={"convert": 1})
        with mock.patch.object(webapp.time, "time", return_value=self.now):
            stats = self.client.get("/api/history/stats?days=30").get_json()["by_mode"]
        by = {s["mode"]: s for s in stats}
        self.assertEqual(set(by), {"full", "audio"})
        self.assertEqual((by["full"]["files"], by["full"]["avg_convert_s"], by["full"]["avg_total_s"]), (2, 150, 160))
        self.assertEqual((by["audio"]["files"], by["audio"]["saved_bytes"]), (1, 1))

    def test_history_stats_summary(self):
        self.row(1, orig=10, enc=4, age_days=60)
        self.row(2, orig=10, enc=6, age_days=2)
        self.row(2, orig=10, enc=5, age_days=1)        # same original converted again: only the latest counts
        self.row(3, status="failed", age_days=1)
        self.row(4, orig=None, enc=None, age_days=1)   # sizes unknown: counted, kept out of the sizes
        self.row(0, kind="movie", tmdb="603", title="Matrix", orig=20, enc=10, age_days=0.5, source="/m/F/M.mkv")
        with mock.patch.object(webapp.time, "time", return_value=self.now):
            month = self.client.get("/api/history/stats?days=30").get_json()["summary"]
            every = self.client.get("/api/history/stats?days=0").get_json()
        self.assertEqual((month["files"], month["original_bytes"], month["encoded_bytes"], month["saved_bytes"]),
                         (3, 30, 15, 15))
        self.assertEqual(month["last"]["title"], "Matrix")
        self.assertEqual(every["summary"]["files"], 4)
        self.assertEqual(every["summary"]["original_bytes"], 40)
        self.assertEqual({m["mode"]: m["files"] for m in every["by_mode"]}, {"full": 5})


if __name__ == "__main__":
    unittest.main()
