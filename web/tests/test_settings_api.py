import base64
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
from automation import AutoQueue  # noqa: E402

CONFIG = """[Paths]
work_dir = C:\\work

[Behavior]
platform_target = qsv-fast
sonarr_host = localhost
sonarr_port = 8989
sonarr_apikey =
sonarr_ssl = false
sonarr_webroot =

[Automation]
enabled = true
webhook_token = segredo
plex_url = http://plex:32400
plex_token = abcd9f3c
"""

PROFILE = """[Audio]
codec = aac
max-channels = 2
force-default = True
languages = por

[Sonarr]
host = localhost
port = 8989
ssl = False
webroot =
apikey =

[Plex]
host = localhost
port = 32400
ssl = True
token =

[Subtitle.Subliminal.Auth]
opensubtitles = user:senha
"""


class SettingsApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.ini = d / "config.ini"
        self.ini.write_text(CONFIG, encoding="utf-8")
        self.profiles = d / "profiles"
        self.profiles.mkdir()
        for name in ("autoProcess.qsv.fast.ini", "autoProcess.ini"):
            (self.profiles / name).write_text(PROFILE, encoding="utf-8")
        q = AutoQueue(d / "q.json")
        q.load()
        self.patches = [mock.patch.object(webapp, "CONFIG_INI", self.ini),
                        mock.patch.object(webapp, "PROFILES_DIR", self.profiles),
                        mock.patch.object(webapp, "auto_queue", q)]
        for p in self.patches:
            p.start()
        self.secrets = d / "secrets.ini"
        store.configure_secrets(self.ini, self.secrets)
        self.client = webapp.app.test_client()

    def tearDown(self):
        store.configure_secrets(webapp.CONFIG_INI, webapp.SECRETS_INI)
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_integration_sonarr_key_goes_to_secrets(self):
        r = self.client.post("/api/settings/integration/sonarr",
                             json={"url": "http://10.0.0.5:8989/sonarr", "apikey": "K123"})
        self.assertEqual(r.status_code, 200, r.get_json())
        cfg = webapp.read_config()
        self.assertEqual((cfg["sonarr_host"], cfg["sonarr_port"], cfg["sonarr_webroot"], cfg["sonarr_apikey"], cfg["sonarr_ssl"]),
                         ("10.0.0.5", 8989, "/sonarr", "K123", False))
        self.assertNotIn("K123", self.ini.read_text(encoding="utf-8"))
        self.assertEqual(store._read_plain(self.secrets)["Sonarr"]["apikey"], "K123")
        for name in ("autoProcess.qsv.fast.ini", "autoProcess.ini"):  # profiles never get credentials
            self.assertEqual((self.profiles / name).read_text(encoding="utf-8"), PROFILE)
        data = self.client.get("/api/settings").get_json()
        self.assertEqual(data["integrations"]["sonarr"], {"url": "http://10.0.0.5:8989/sonarr", "apikey": "****K123"})
        self.assertNotIn("K123\"", str(data).replace("****K123", ""))

    def test_plex_masked_kept_and_moved_to_secrets(self):
        # plex_token still in config.ini (installs before secrets.ini) is read, then moved on save.
        self.assertEqual(webapp.read_automation_config()["plex_token"], "abcd9f3c")
        r = self.client.post("/api/settings/integration/plex", json={"url": "https://10.0.0.6:32400", "token": "****9f3c"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(webapp.read_automation_config()["plex_token"], "abcd9f3c")
        self.assertEqual(webapp.read_automation_config()["plex_url"], "https://10.0.0.6:32400")
        self.assertNotIn("abcd9f3c", self.ini.read_text(encoding="utf-8"))
        self.assertEqual(store._read_plain(self.secrets)["Plex"]["token"], "abcd9f3c")
        self.assertEqual(store.read_ini(self.profiles / "autoProcess.ini")["Plex"]["token"], "")

    def test_invalid_port_400(self):
        before = self.ini.read_text(encoding="utf-8")
        r = self.client.post("/api/settings/integration/sonarr", json={"url": "http://h:abc"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.ini.read_text(encoding="utf-8"), before)

    def test_invalid_time_400(self):
        before = self.ini.read_text(encoding="utf-8")
        r = self.client.post("/api/settings/group/automation", json={"window_start": "25:00"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("window_start", r.get_json()["error"])
        self.assertEqual(self.ini.read_text(encoding="utf-8"), before)

    def test_group_media_manager(self):
        r = self.client.post("/api/settings/group/media_manager", json={"min_size_mb": "1500", "prefetch": 3})
        self.assertEqual(r.status_code, 200, r.get_json())
        parser = store.read_ini(self.ini)
        self.assertEqual((parser["Behavior"]["min_size_mb"], parser["Behavior"]["prefetch"]), ("1500", "3"))
        g = self.client.get("/api/settings").get_json()["groups"]["media_manager"]
        self.assertEqual(g["values"]["prefetch"], 3)

    def test_unknown_field_400(self):
        r = self.client.post("/api/settings/group/automation", json={"nao_existe": "1"})
        self.assertEqual(r.status_code, 400)

    def test_profile_read_hides_integrations_and_types(self):
        data = self.client.get("/api/settings/profiles/autoProcess.ini").get_json()
        sections = {s["section"]: {f["key"]: f for f in s["fields"]} for s in data["sections"]}
        self.assertNotIn("Sonarr", sections)
        self.assertNotIn("Plex", sections)
        self.assertEqual(sections["Audio"]["force-default"]["kind"], "bool")
        self.assertEqual(sections["Audio"]["max-channels"]["kind"], "number")
        self.assertEqual(sections["Audio"]["languages"]["kind"], "text")
        names = self.client.get("/api/settings/profiles").get_json()["profiles"]
        self.assertEqual(names, ["autoProcess.ini", "autoProcess.qsv.fast.ini"])

    def test_profile_write_existing_only(self):
        url = "/api/settings/profiles/autoProcess.ini"
        ok = self.client.post(url, json={"section": "Audio", "key": "languages", "value": "por, eng"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(store.read_ini(self.profiles / "autoProcess.ini")["Audio"]["languages"], "por, eng")
        self.assertEqual(self.client.post(url, json={"section": "Audio", "key": "nova", "value": "x"}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"section": "Sonarr", "key": "host", "value": "x"}).status_code, 400)
        self.assertEqual(self.client.post("/api/settings/profiles/..%2Fconfig.ini",
                                          json={"section": "Paths", "key": "work_dir", "value": "x"}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"section": "Audio", "key": "max-channels", "value": "dois"}).status_code, 400)
        self.assertEqual(self.client.post(url, json={"section": "Audio", "key": "force-default", "value": False}).status_code, 200)
        self.assertEqual(store.read_ini(self.profiles / "autoProcess.ini")["Audio"]["force-default"], "False")

    def test_webhook_basic_auth(self):
        auth = base64.b64encode(b"sonarr:segredo").decode()
        r = self.client.post("/api/auto/sonarr", json={"eventType": "Test"}, headers={"Authorization": f"Basic {auth}"})
        self.assertEqual(r.status_code, 200)
        bad = base64.b64encode(b"sonarr:errado").decode()
        r = self.client.post("/api/auto/sonarr", json={"eventType": "Test"}, headers={"Authorization": f"Basic {bad}"})
        self.assertEqual(r.status_code, 403)

    def test_webhook_token_revealed_once(self):
        r = self.client.post("/api/settings/webhook-token").get_json()
        token = r["webhook_token"]
        self.assertGreater(len(token), 10)
        data = self.client.get("/api/settings").get_json()
        self.assertEqual(data["webhook"]["token"], "****" + token[-4:])
        self.assertNotIn("token=", data["webhook"]["url"])


if __name__ == "__main__":
    unittest.main()
