"""secrets.ini: credentials out of config.ini and the converter profiles."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import settings_store as store  # noqa: E402

CONFIG = """[Behavior]
sonarr_host = 10.0.0.5
sonarr_apikey = SONARRKEY

[Automation]
enabled = false
webhook_token = WEBHOOK
plex_url = http://plex:32400
plex_token = PLEXTOKEN

[Telegram]
enabled = true
bot_token = 123:BOT
chat_id = -100

[Radarr]
url = http://radarr:7878
apikey = RADARRKEY
"""

PROFILE = """[Converter]
ffmpeg = ffmpeg

[Sonarr]
host = 10.0.0.5
apikey = SONARRKEY

[Plex]
refresh = False
token = OLDPLEX
username = eu

[Sickbeard]
pass = velha

[Subtitle.Subliminal.Auth]
opensubtitles = user:senha
"""


class SecretsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.cfg = d / "config.ini"
        self.secrets = d / "secrets.ini"
        self.profiles = d / "profiles"
        self.profiles.mkdir()
        self.cfg.write_text(CONFIG, encoding="utf-8")
        (self.profiles / "autoProcess.ini").write_text(PROFILE, encoding="utf-8")
        self.saved = dict(store._registered)
        store.configure_secrets(self.cfg, self.secrets)

    def tearDown(self):
        store._registered.update(self.saved)
        self.tmp.cleanup()

    def test_migrate_moves_everything_and_reads_back(self):
        report = store.migrate_secrets(self.cfg, self.secrets, self.profiles)
        self.assertTrue(report)
        cfg_text = self.cfg.read_text(encoding="utf-8")
        for secret in ("SONARRKEY", "WEBHOOK", "PLEXTOKEN", "123:BOT", "RADARRKEY"):
            self.assertNotIn(secret, cfg_text)
        prof_text = (self.profiles / "autoProcess.ini").read_text(encoding="utf-8")
        for secret in ("SONARRKEY", "OLDPLEX", "velha", "user:senha", "= eu"):
            self.assertNotIn(secret, prof_text)
        self.assertIn("ffmpeg = ffmpeg", prof_text)  # settings untouched
        sec = store._read_plain(self.secrets)
        self.assertEqual(sec["Sonarr"]["apikey"], "SONARRKEY")
        self.assertEqual(sec["Plex"]["token"], "PLEXTOKEN")  # config.ini value wins over the profile copy
        self.assertEqual(sec["Telegram"]["bot_token"], "123:BOT")
        self.assertEqual(sec["Automation"]["webhook_token"], "WEBHOOK")
        # Callers keep reading config.ini keys.
        parsed = store.read_ini(self.cfg)
        self.assertEqual(parsed["Behavior"]["sonarr_apikey"], "SONARRKEY")
        self.assertEqual(parsed["Telegram"]["chat_id"], "-100")
        self.assertEqual(store.integration_values(self.cfg, "radarr"), {"url": "http://radarr:7878", "apikey": "RADARRKEY"})
        if os.name == "posix":
            self.assertEqual(self.secrets.stat().st_mode & 0o777, 0o600)

    def test_migrate_is_idempotent_and_keeps_existing_secret(self):
        self.secrets.write_text("[Sonarr]\napikey = NOVA\n", encoding="utf-8")
        store.migrate_secrets(self.cfg, self.secrets, self.profiles)
        self.assertEqual(store.migrate_secrets(self.cfg, self.secrets, self.profiles), [])
        self.assertEqual(store._read_plain(self.secrets)["Sonarr"]["apikey"], "NOVA")

    def test_write_routes_secret_keys(self):
        store.write_ini_updates(self.cfg, [("Telegram", "bot_token", "999:NEW"), ("Telegram", "chat_id", "-200")])
        text = self.cfg.read_text(encoding="utf-8")
        self.assertNotIn("999:NEW", text)
        self.assertNotIn("123:BOT", text)  # old copy blanked
        self.assertIn("chat_id = -200", text)
        self.assertEqual(store.read_ini(self.cfg)["Telegram"]["bot_token"], "999:NEW")

    def test_unregistered_file_is_plain(self):
        other = Path(self.tmp.name) / "other.ini"
        store.write_ini_updates(other, [("Behavior", "sonarr_apikey", "X")])
        self.assertIn("sonarr_apikey = X", other.read_text(encoding="utf-8"))

    def test_masked_group_value_kept(self):
        store.migrate_secrets(self.cfg, self.secrets, self.profiles)
        group = store.read_group(self.cfg, "telegram")
        self.assertEqual(group["values"]["bot_token"], "****:BOT")
        store.write_group(self.cfg, "telegram", {"bot_token": "****:BOT"})
        self.assertEqual(store._read_plain(self.secrets)["Telegram"]["bot_token"], "123:BOT")


if __name__ == "__main__":
    unittest.main()
