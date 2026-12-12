import socket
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

import settings_store as store  # noqa: E402

INI = """[Behavior]
skip_tag = -FeliX

[Telegram]
enabled = true
bot_token = 123:segredo
chat_id = 42
failure_chat_id = 43
"""

GB = 1_000_000_000


def ev(ep, status="success", error=None):
    return {"series": "Andor", "season": 2, "episode": ep, "status": status, "error": error,
            "original_bytes": 2 * GB, "encoded_bytes": GB, "tvdb_id": "393189", "output": "x" if status == "success" else None}


class NotifyAppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ini = Path(self.tmp.name) / "config.ini"
        self.ini.write_text(INI, encoding="utf-8")
        self.patch = mock.patch.object(webapp, "CONFIG_INI", self.ini)
        self.patch.start()
        self.client = webapp.app.test_client()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_instance_default_hostname(self):
        self.assertEqual(webapp.instance_name(), socket.gethostname())

    def test_instance_custom(self):
        store.write_group(self.ini, "instance", {"name": "servidor-casa"})
        self.assertEqual(webapp.instance_name(), "servidor-casa")
        self.assertEqual(self.client.get("/api/instance").get_json(), {"name": "servidor-casa"})

    def test_telegram_config_reads_ini(self):
        cfg = webapp.telegram_config()
        self.assertEqual((cfg.enabled, cfg.bot_token, cfg.chat_id, cfg.failure_chat_id), (True, "123:segredo", "42", "43"))
        self.assertEqual(cfg.instance, socket.gethostname())

    def test_series_event_notifies_right_away(self):
        job = {}
        with mock.patch.object(webapp, "_background") as bg, \
                mock.patch.object(webapp, "_record_episode"), mock.patch.object(webapp, "_on_series_event"):
            webapp._track_message(job, {"type": "series_event", "data": ev(1)}, "job1")
        bg.assert_called_once()
        self.assertIs(bg.call_args.args[0], webapp._notify_event)
        self.assertEqual(bg.call_args.args[1]["episode"], 1)

    def test_event_success_message(self):
        with mock.patch.object(webapp, "notify_send", return_value=True) as send, \
                mock.patch.object(webapp, "_poster_for", return_value=b"img"):
            webapp._notify_event(ev(2))
        send.assert_called_once()
        self.assertIn("S02E02", send.call_args.args[1])
        self.assertEqual(send.call_args.kwargs.get("photo"), b"img")
        self.assertFalse(send.call_args.kwargs.get("failure"))

    def test_event_failure_message(self):
        with mock.patch.object(webapp, "notify_send", return_value=True) as send:
            webapp._notify_event(ev(3, "failed", "Validação: tamanho"))
        send.assert_called_once()
        self.assertTrue(send.call_args.kwargs["failure"])
        self.assertIn("Validação: tamanho", send.call_args.args[1])

    def test_event_disabled_is_silent(self):
        store.write_group(self.ini, "telegram", {"enabled": "false"})
        with mock.patch.object(webapp, "notify_send") as send:
            webapp._notify_event(ev(1))
        send.assert_not_called()

    def test_job_finished_with_events_sends_nothing_more(self):
        job = {"exit_code": 1, "series_events": [ev(1), ev(3, "failed", "x")]}
        with mock.patch.object(webapp, "notify_send", return_value=True) as send:
            webapp._notify_job_finished(job)
        send.assert_not_called()

    def test_poster_download_uses_certifi_context(self):
        series = [{"images": [{"coverType": "poster", "remoteUrl": "https://img/x.jpg"}]}]
        seen = {}

        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, n): return b"jpg"

        def fake(req, timeout=None, context=None):
            seen["context"] = context
            return Resp()
        with mock.patch.object(webapp, "_auto_sonarr_request", return_value=series), \
                mock.patch.object(webapp, "urlopen", fake):
            self.assertEqual(webapp._poster_for([ev(1)]), b"jpg")
        self.assertIsNotNone(seen.get("context"))

    def test_job_crash_without_events_sends_failure(self):
        job = {"exit_code": 2, "series_events": [], "history": [{"type": "log", "text": "linha final"}]}
        with mock.patch.object(webapp, "notify_send", return_value=True) as send:
            webapp._notify_job_finished(job)
        self.assertEqual(send.call_count, 1)
        self.assertTrue(send.call_args.kwargs["failure"])
        self.assertIn("linha final", send.call_args.args[1])

    def test_clean_job_without_events_is_silent(self):
        with mock.patch.object(webapp, "notify_send") as send:
            webapp._notify_job_finished({"exit_code": 0, "series_events": []})
        send.assert_not_called()

    def test_telegram_test_route(self):
        with mock.patch.object(webapp, "notify_send", return_value=True) as send:
            resp = self.client.post("/api/settings/telegram/test")
        self.assertEqual(resp.get_json()["ok"], True)
        self.assertEqual(send.call_count, 2)

    def test_settings_lists_new_groups(self):
        groups = self.client.get("/api/settings").get_json()["groups"]
        self.assertEqual(groups["telegram"]["values"]["bot_token"], "****redo")
        self.assertIn("instance", groups)

    def test_bot_token_masked_kept(self):
        store.write_group(self.ini, "telegram", {"bot_token": "****redo", "chat_id": "99"})
        self.assertEqual(webapp.telegram_config().bot_token, "123:segredo")
        self.assertEqual(webapp.telegram_config().chat_id, "99")


if __name__ == "__main__":
    unittest.main()
