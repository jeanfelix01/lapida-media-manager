import io
import sys
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from notify import TelegramConfig, format_failure, format_job_done, format_warning, send  # noqa: E402

CFG = TelegramConfig(enabled=True, bot_token="123:abc", chat_id="c", topic_id="9", failure_chat_id="fc",
                     instance="servidor-casa")
GB = 1_000_000_000


class FakeOpener:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        answer = self.answers.pop(0) if self.answers else 200
        if isinstance(answer, Exception):
            raise answer
        if answer != 200:
            raise HTTPError(req.full_url, answer, "err", {}, io.BytesIO(b"{}"))
        return io.BytesIO(b'{"ok": true}')

    def body(self, i=-1):
        return parse_qs(self.requests[i].data.decode("utf-8"))


def no_call(*a, **k):
    raise AssertionError("não devia chamar a rede")


class SendTests(unittest.TestCase):
    def setUp(self):
        self.sleeps = []

    def send(self, cfg, text, opener, **kw):
        return send(cfg, text, opener=opener, sleep=self.sleeps.append, **kw)

    def test_disabled_makes_no_call(self):
        self.assertFalse(self.send(TelegramConfig(False, "t", "c"), "x", no_call))

    def test_missing_token_no_call(self):
        self.assertFalse(self.send(TelegramConfig(True, "", "c"), "x", no_call))
        self.assertFalse(self.send(TelegramConfig(True, "t", ""), "x", no_call))

    def test_retries_on_429_then_ok(self):
        op = FakeOpener(429, 200)
        self.assertTrue(self.send(CFG, "x", op))
        self.assertEqual(len(op.requests), 2)
        self.assertEqual(self.sleeps, [5])

    def test_gives_up_after_3(self):
        op = FakeOpener(500, 500, 500)
        self.assertFalse(self.send(CFG, "x", op))
        self.assertEqual(len(op.requests), 3)

    def test_network_error_retried(self):
        op = FakeOpener(URLError("down"), 200)
        self.assertTrue(self.send(CFG, "x", op))

    def test_400_not_retried(self):
        op = FakeOpener(400)
        self.assertFalse(self.send(CFG, "x", op))
        self.assertEqual(len(op.requests), 1)

    def test_failure_goes_to_failure_chat(self):
        op = FakeOpener(200)
        self.send(CFG, "x", op, failure=True)
        body = op.body()
        self.assertEqual(body["chat_id"], ["fc"])
        self.assertNotIn("message_thread_id", body)

    def test_failure_falls_back_to_chat(self):
        op = FakeOpener(200)
        self.send(TelegramConfig(True, "t", "c"), "x", op, failure=True)
        self.assertEqual(op.body()["chat_id"], ["c"])

    def test_topic_on_success(self):
        op = FakeOpener(200)
        self.send(CFG, "x", op)
        self.assertEqual(op.body()["message_thread_id"], ["9"])
        self.assertIn("/bot123:abc/sendMessage", op.requests[0].full_url)

    def test_photo_falls_back_to_message(self):
        op = FakeOpener(400, 200)
        self.assertTrue(self.send(CFG, "x", op, photo=b"\x89PNG"))
        self.assertIn("sendPhoto", op.requests[0].full_url)
        self.assertIn("sendMessage", op.requests[1].full_url)

    def test_instance_prefix_and_escape(self):
        op = FakeOpener(200)
        self.send(TelegramConfig(True, "t", "c", instance="home<srv>"), "oi", op)
        text = op.body()["text"][0]
        self.assertTrue(text.startswith("<b>[home&lt;srv&gt;]</b> "))
        self.assertEqual(op.body()["parse_mode"], ["HTML"])


class FormatTests(unittest.TestCase):
    def test_format_job_done_totals(self):
        files = [{"series": "Andor", "season": 2, "episode": e, "original_bytes": 2 * GB, "encoded_bytes": GB}
                 for e in (1, 2)]
        text = format_job_done(files)
        self.assertIn("Andor", text)
        self.assertIn("S02E01", text)
        self.assertIn("4,0 GB → 2,0 GB (−50%)", text)

    def test_format_mode_and_time(self):
        text = format_job_done([{"series": "Blue Bloods", "season": 6, "episode": 15, "original_bytes": 2 * GB,
                                 "encoded_bytes": GB, "mode": "video+legendas",
                                 "timings": {"download": 70, "convert": 540, "validate": 30, "upload": 95}}])
        self.assertIn("Modo: video+legendas", text)
        self.assertIn("Tempo: 12min15s (download 1min10s, conversão 9min, validação 30s, envio 1min35s)", text)

    def test_format_without_mode_or_time(self):
        text = format_job_done([{"series": "X", "season": 1, "episode": 1, "original_bytes": 2, "encoded_bytes": 1}])
        self.assertNotIn("Modo", text)
        self.assertNotIn("Tempo", text)

    def test_format_movie(self):
        text = format_job_done([{"kind": "movie", "title": "The Matrix", "year": "1999",
                                 "original_bytes": 10 * GB, "encoded_bytes": 3 * GB}])
        self.assertIn("The Matrix (1999)", text)
        self.assertIn("(−70%)", text)

    def test_format_escapes(self):
        self.assertIn("&lt;b&gt;", format_job_done([{"series": "<b>", "season": 1, "episode": 1,
                                                    "original_bytes": 2, "encoded_bytes": 1}]))

    def test_format_failure_truncates(self):
        text = format_failure("Andor S02E01", "conversão", "x" * 2000)
        self.assertIn("Andor S02E01", text)
        self.assertLess(len(text), 1100)

    def test_format_warning(self):
        self.assertIn("cuidado", format_warning("cuidado"))


GODADDY_G2 = """-----BEGIN CERTIFICATE-----
MIIDxTCCAq2gAwIBAgIBADANBgkqhkiG9w0BAQsFADCBgzELMAkGA1UEBhMCVVMx
EDAOBgNVBAgTB0FyaXpvbmExEzARBgNVBAcTClNjb3R0c2RhbGUxGjAYBgNVBAoT
EUdvRGFkZHkuY29tLCBJbmMuMTEwLwYDVQQDEyhHbyBEYWRkeSBSb290IENlcnRp
ZmljYXRlIEF1dGhvcml0eSAtIEcyMB4XDTA5MDkwMTAwMDAwMFoXDTM3MTIzMTIz
NTk1OVowgYMxCzAJBgNVBAYTAlVTMRAwDgYDVQQIEwdBcml6b25hMRMwEQYDVQQH
EwpTY290dHNkYWxlMRowGAYDVQQKExFHb0RhZGR5LmNvbSwgSW5jLjExMC8GA1UE
AxMoR28gRGFkZHkgUm9vdCBDZXJ0aWZpY2F0ZSBBdXRob3JpdHkgLSBHMjCCASIw
DQYJKoZIhvcNAQEBBQADggEPADCCAQoCggEBAL9xYgjx+lk09xvJGKP3gElY6SKD
E6bFIEMBO4Tx5oVJnyfq9oQbTqC023CYxzIBsQU+B07u9PpPL1kwIuerGVZr4oAH
/PMWdYA5UXvl+TW2dE6pjYIT5LY/qQOD+qK+ihVqf94Lw7YZFAXK6sOoBJQ7Rnwy
DfMAZiLIjWltNowRGLfTshxgtDj6AozO091GB94KPutdfMh8+7ArU6SSYmlRJQVh
GkSBjCypQ5Yj36w6gZoOKcUcqeldHraenjAKOc7xiID7S13MMuyFYkMlNAJWJwGR
tDtwKj9useiciAF9n9T521NtYJ2/LOdYq7hfRvzOxBsDPAnrSTFcaUaz4EcCAwEA
AaNCMEAwDwYDVR0TAQH/BAUwAwEB/zAOBgNVHQ8BAf8EBAMCAQYwHQYDVR0OBBYE
FDqahQcQZyi27/a9BUFuIMGU2g/eMA0GCSqGSIb3DQEBCwUAA4IBAQCZ21151fmX
WWcDYfF+OwYxdS2hII5PZYe096acvNjpL9DbWu7PdIxztDhC2gV7+AJ1uP2lsdeu
9tfeE8tTEH6KRtGX+rcuKxGrkLAngPnon1rpN5+r5N9ss4UXnT3ZJE95kTXWXwTr
gIOrmgIttRD02JDHBHNA7XIloKmf7J6raBKZV8aPEjoJpL1E/QYVN8Gb5DKj7Tjo
2GTzLH4U/ALqn83/B2gX2yKQOC16jdFU8WnjXzPKej17CuPKf1855eJ1usV2GDPO
LPAvTK33sefOT6jEm0pUBsV/fdUID+Ic/n4XuKxe9tQWskMJDE32p2u0mYRlynqI
4uJEvlz36hz1
-----END CERTIFICATE-----
"""


class TlsTests(unittest.TestCase):
    """O Windows do servidor baixa raízes sob demanda e o Python só lê as já instaladas:
    sem a raiz GoDaddy G2 o api.telegram.org falhava com CERTIFICATE_VERIFY_FAILED."""

    def setUp(self):
        import tempfile, types
        import notify
        self.notify = notify
        tmp = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False)
        tmp.write(GODADDY_G2)
        tmp.close()
        self.addCleanup(Path(tmp.name).unlink)
        fake = types.ModuleType("certifi")
        fake.where = lambda: tmp.name
        self._old = sys.modules.get("certifi")
        sys.modules["certifi"] = fake
        self.addCleanup(self._restore)

    def _restore(self):
        if self._old is None:
            sys.modules.pop("certifi", None)
        else:
            sys.modules["certifi"] = self._old

    def test_context_includes_certifi_roots(self):
        ctx = self.notify._ssl_context()
        subjects = [str(c.get("subject")) for c in ctx.get_ca_certs()]
        self.assertTrue(any("Go Daddy Root Certificate Authority - G2" in s for s in subjects), subjects)

    def test_context_without_certifi_still_works(self):
        sys.modules["certifi"] = None  # import certifi -> ImportError
        ctx = self.notify._ssl_context()
        self.assertTrue(ctx.check_hostname)

    def test_default_opener_passes_context(self):
        seen = {}

        def fake_urlopen(req, timeout=None, context=None):
            seen["context"] = context
            return io.BytesIO(b'{"ok": true}')

        old = self.notify.urlopen
        self.notify.urlopen = fake_urlopen
        try:
            self.assertTrue(send(CFG, "oi", sleep=lambda s: None))
        finally:
            self.notify.urlopen = old
        self.assertIsNotNone(seen.get("context"))


if __name__ == "__main__":
    unittest.main()
