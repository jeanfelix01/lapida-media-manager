import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import settings_store  # noqa: E402
from settings_store import (  # noqa: E402
    join_url,
    keep_secret,
    mask,
    split_url,
    update_ini_value,
    write_ini_updates,
)

PROFILE = """[Audio]
# comentario que deve ficar
codec = aac
filter = aresample=async=1
max-channels = 2

[Subtitle]
languages = por
"""


class UrlAndSecretTests(unittest.TestCase):
    def test_split_url(self):
        self.assertEqual(split_url("http://192.168.15.10:8989/sonarr/"),
                         {"host": "192.168.15.10", "port": 8989, "ssl": False, "webroot": "/sonarr"})
        self.assertEqual(split_url("https://sonarr.lan"),
                         {"host": "sonarr.lan", "port": 443, "ssl": True, "webroot": ""})
        self.assertEqual(split_url("192.168.0.2:32400"),
                         {"host": "192.168.0.2", "port": 32400, "ssl": False, "webroot": ""})
        self.assertEqual(join_url("10.0.0.5", 8989, False, "/sonarr"), "http://10.0.0.5:8989/sonarr")
        self.assertEqual(join_url("", 8989, False, ""), "")

    def test_split_url_invalid(self):
        with self.assertRaises(ValueError):
            split_url("http://host:abc")
        with self.assertRaises(ValueError):
            split_url("ftp://host")

    def test_mask(self):
        self.assertEqual(mask("abcdef123456"), "****3456")
        self.assertEqual(mask(""), "")
        self.assertEqual(keep_secret("****3456", "abc"), "abc")
        self.assertEqual(keep_secret("", "abc"), "")
        self.assertEqual(keep_secret("novo", "abc"), "novo")


class IniWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "autoProcess.test.ini"
        self.path.write_text(PROFILE, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_update_preserves_comments_and_equals(self):
        write_ini_updates(self.path, [("Audio", "codec", "ac3")], create=False)
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("# comentario que deve ficar\n", text)
        self.assertIn("filter = aresample=async=1\n", text)
        self.assertIn("codec = ac3\n", text)

    def test_update_existing_only(self):
        with self.assertRaises(KeyError):
            write_ini_updates(self.path, [("Audio", "nova-chave", "x")], create=False)
        with self.assertRaises(KeyError):
            write_ini_updates(self.path, [("Nada", "codec", "x")], create=False)
        self.assertEqual(self.path.read_text(encoding="utf-8"), PROFILE)

    def test_create_adds_section(self):
        lines = update_ini_value(PROFILE.splitlines(keepends=True), "Automation", "enabled", "true")
        self.assertIn("[Automation]\n", "".join(lines))

    def test_daily_bak(self):
        write_ini_updates(self.path, [("Audio", "codec", "ac3")], create=False)
        write_ini_updates(self.path, [("Audio", "codec", "eac3")], create=False)
        baks = list(Path(self.tmp.name).glob("*.bak"))
        self.assertEqual(len(baks), 1)
        self.assertEqual(baks[0].read_text(encoding="utf-8"), PROFILE)


class ValidateOutputFieldTests(unittest.TestCase):
    def test_validate_output_field(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.ini"
            cfg.write_text("[Behavior]\nmode = full\n", encoding="utf-8")
            self.assertIs(settings_store.read_group(cfg, "media_manager")["values"]["validate_output"], True)
            settings_store.write_group(cfg, "media_manager", {"validate_output": False})
            self.assertIn("validate_output = false", cfg.read_text(encoding="utf-8"))
            self.assertIs(settings_store.read_group(cfg, "media_manager")["values"]["validate_output"], False)


if __name__ == "__main__":
    unittest.main()
