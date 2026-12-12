"""Per-job runner logs and per-item logs (queue and history "Log" buttons)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from apptest import webapp  # noqa: E402
except ImportError as exc:
    raise unittest.SkipTest(f"flask indisponivel: {exc}")

from queue_db import DbAutoQueue  # noqa: E402
from test_app_store import StoreAppBase  # noqa: E402

JOB = "0123456789abcdef0123456789abcdef"


class LogTestBase(StoreAppBase):
    def setUp(self):
        super().setUp()
        self.logs = Path(self.tmp.name) / "logs"
        self.queue = DbAutoQueue(self.store)
        for p in (mock.patch.object(webapp, "JOB_LOG_DIR", self.logs / "jobs"),
                  mock.patch.object(webapp, "AUTO_LOG_FILE", self.logs / "automation.log"),
                  mock.patch.object(webapp, "auto_queue", self.queue)):
            p.start()
            self.patches.append(p)
        self.client = webapp.app.test_client()


class JobLogTests(LogTestBase):
    def test_runner_messages_are_written_without_progress_spam(self):
        webapp._job_log_append(JOB, {"type": "cmd", "text": "python run_sma_series.py"})
        webapp._job_log_append(JOB, {"type": "log", "text": "Arquivo: Andor.S01E01.mkv"})
        webapp._job_log_append(JOB, {"type": "progress", "text": "Progresso: 45%"})
        webapp._job_log_append(JOB, {"type": "error", "text": "ffmpeg falhou"})
        webapp._job_log_append(JOB, {"type": "series_event", "data": {"source": "Y:/Andor.S01E01.mkv",
                                                                      "status": "failed", "error": "Validação: duração"}})
        text = (self.logs / "jobs" / f"{JOB}.log").read_text(encoding="utf-8")
        self.assertIn("python run_sma_series.py", text)
        self.assertIn("Arquivo: Andor.S01E01.mkv", text)
        self.assertIn("ffmpeg falhou", text)
        self.assertIn("Validação: duração", text)
        self.assertNotIn("45%", text)

    def test_route_serves_log(self):
        webapp._job_log_append(JOB, {"type": "log", "text": "linha um"})
        data = self.client.get(f"/api/logs/job/{JOB}").get_json()
        self.assertTrue(data["found"])
        self.assertIn("linha um", data["text"])

    def test_route_missing_log_is_not_an_error(self):
        resp = self.client.get(f"/api/logs/job/{JOB}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["found"], False)
        self.assertIn("não encontrado", resp.get_json()["message"])

    def test_route_rejects_path_tricks(self):
        self.assertEqual(self.client.get("/api/logs/job/..%2F..%2Fapp").status_code, 400)
        self.assertEqual(self.client.get("/api/logs/job/abc.log").status_code, 400)

    def test_big_log_served_from_the_end(self):
        (self.logs / "jobs").mkdir(parents=True)
        (self.logs / "jobs" / f"{JOB}.log").write_bytes(b"x" * (webapp.LOG_SERVE_MAX + 100) + b"\nFIM\n")
        data = self.client.get(f"/api/logs/job/{JOB}").get_json()
        self.assertTrue(data["truncated"])
        self.assertTrue(data["text"].endswith("FIM\n"))
        self.assertLessEqual(len(data["text"]), webapp.LOG_SERVE_MAX)


class ItemLogTests(LogTestBase):
    def add(self, **fields):
        item = {"id": "i1", "status": "failed", "local_path": "Y:\\S\\Andor\\Andor.S01E01.mkv", "series_title": "Andor",
                "series_id": 7, "season": 1, "episode": 1, "error": "arquivo nao apareceu no drive em 24h"}
        item.update(fields)
        self.queue.add([item])
        return item

    def test_item_log_has_error_job_log_and_automation_lines(self):
        self.add(job_id=JOB)
        webapp._job_log_append(JOB, {"type": "log", "text": "convertendo Andor"})
        webapp._auto_log_line("[auto] Andor S01E01: aguardando arquivo")
        webapp._auto_log_line("[auto] Outra S02E03: convertida")
        data = self.client.get("/api/auto/queue/i1/log").get_json()
        self.assertEqual(data["error"], "arquivo nao apareceu no drive em 24h")
        self.assertTrue(data["job"]["found"])
        self.assertIn("convertendo Andor", data["job"]["text"])
        self.assertEqual(len(data["automation"]), 1)
        self.assertIn("Andor S01E01", data["automation"][0])

    def test_item_without_job_says_so(self):
        self.add()
        data = self.client.get("/api/auto/queue/i1/log").get_json()
        self.assertIsNone(data["job"])

    def test_item_job_log_deleted(self):
        self.add(job_id=JOB)
        data = self.client.get("/api/auto/queue/i1/log").get_json()
        self.assertFalse(data["job"]["found"])

    def test_failed_item_shows_its_last_job_log(self):
        self.add(job_id=None, last_job_id=JOB)
        webapp._job_log_append(JOB, {"type": "error", "text": "ffmpeg morreu"})
        data = self.client.get("/api/auto/queue/i1/log").get_json()
        self.assertEqual(data["job_id"], JOB)
        self.assertIn("ffmpeg morreu", data["job"]["text"])

    def test_unknown_item_404(self):
        self.assertEqual(self.client.get("/api/auto/queue/nada/log").status_code, 404)


if __name__ == "__main__":
    unittest.main()
