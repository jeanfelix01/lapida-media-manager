"""sma_manager: reading the conversion plan printed by SMA's manual.py -oo."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

import sma_manager  # noqa: E402


class ParsePlanTests(unittest.TestCase):
    def test_posix_paths(self):
        out = 'Options only mode enabled\n\n{\n  "output": {"source": ["/tmp/a.mkv"]},\n' \
              '  "ffmpeg_commands": ["ffmpeg -i /tmp/a.mkv -c:s:0 copy -y /tmp/b.mkv"]\n}\n'
        plan = sma_manager.parse_plan(out)
        self.assertEqual(plan["output"]["source"], ["/tmp/a.mkv"])
        self.assertIn("-c:s:0 copy", plan["ffmpeg_commands"][0])

    def test_windows_paths_without_escape(self):
        # what manual.py prints on Windows: backslashes are not escaped (invalid JSON)
        out = 'Loading config file C:\\x\\a.ini.\nOptions only mode enabled\n\n\n{\n' \
              '    "output": {"source": ["C:\\Users\\Home\\AppData\\Local\\Temp\\tmp4m1\\Smoke.S01E01.mkv"]},\n' \
              '    "ffmpeg_commands": ["C:\\ProgramData\\bin\\ffmpeg.exe -i \\"C:\\Users\\a b.mkv\\" -c:s:0 copy -y C:\\Users\\b.mkv"]\n}\n'
        plan = sma_manager.parse_plan(out)
        self.assertEqual(plan["output"]["source"], ["C:\\Users\\Home\\AppData\\Local\\Temp\\tmp4m1\\Smoke.S01E01.mkv"])
        self.assertIn("-c:s:0 copy", plan["ffmpeg_commands"][0])
        self.assertIn('"C:\\Users\\a b.mkv"', plan["ffmpeg_commands"][0])

    def test_no_plan(self):
        with self.assertRaises(ValueError):
            sma_manager.parse_plan("Traceback (most recent call last):\n  boom\n")


if __name__ == "__main__":
    unittest.main()


import os  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
from unittest import mock  # noqa: E402


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


@unittest.skipUnless(shutil.which("git"), "git ausente")
class UpdateTests(unittest.TestCase):
    """update() against real git repos: an 'upstream' and a clone with our local changes."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mm-sma-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        up = self.tmp / "upstream"
        up.mkdir()
        _git(up, "init", "-q", "-b", "master")
        _git(up, "config", "user.email", "t@t")
        _git(up, "config", "user.name", "t")
        _git(up, "config", "core.autocrlf", "false")
        (up / "script.py").write_text("print(1)\n")
        (up / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
        _git(up, "add", "-A")
        _git(up, "commit", "-q", "-m", "c1")
        self.c1 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=up, capture_output=True, text=True).stdout.strip()
        (up / "script.py").write_text("print(2)\n")
        _git(up, "commit", "-q", "-am", "c2")
        self.sma = self.tmp / "sma"
        _git(self.tmp, "clone", "-q", str(up), str(self.sma))
        _git(self.sma, "config", "core.autocrlf", "false")
        _git(self.sma, "checkout", "-q", "--detach", self.c1)
        lock = self.tmp / "sma.lock"
        lock.write_text(f"[sma]\nrepo = {up}\nbranch = master\ncommit = {self.c1}\n")
        for name, value in (("SMA_DIR", self.sma), ("PATCH_DIR", self.tmp / "nopatches"),
                            ("OVERLAY_DIR", self.tmp / "nooverlay"), ("LOCK_FILE", lock)):
            patcher = mock.patch.object(sma_manager, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        mock.patch.object(sma_manager, "ensure_venv", lambda *a, **k: None).start()
        self.addCleanup(mock.patch.stopall)

    def test_mode_only_changes_do_not_block_the_update(self):
        # a clone made on macOS/Linux, used on Windows: every script looks executable-changed
        _git(self.sma, "config", "core.filemode", "true")
        os.chmod(self.sma / "script.py", 0o755)
        with mock.patch.object(sma_manager, "smoke_test", lambda *a, **k: None):
            result = sma_manager.update(log=lambda _m: None)
        self.assertTrue(result["ok"], result)
        self.assertEqual((self.sma / "script.py").read_text(), "print(2)\n")

    def test_failed_update_restores_the_working_tree_byte_for_byte(self):
        patched = b"one\r\nPATCHED\r\ntwo\r\n"
        (self.sma / "crlf.txt").write_bytes(patched)  # stands for our patches
        boom = mock.Mock(side_effect=sma_manager.SmaError("teste falhou"))
        with mock.patch.object(sma_manager, "smoke_test", boom):
            result = sma_manager.update(log=lambda _m: None)
        self.assertFalse(result["ok"])
        self.assertTrue(result["rolled_back"], result)
        self.assertEqual(sma_manager.head(), self.c1)
        self.assertEqual((self.sma / "crlf.txt").read_bytes(), patched)


@unittest.skipUnless(sma_manager.venv_python().is_file(), "SMA não instalado")
class SmaLanguageTests(unittest.TestCase):
    """sma-patches/04: external subtitle suffixes in IETF form (pt-br) are understood."""

    def test_ietf_codes(self):
        code = ("from resources.lang import getAlpha3TCode as g; "
                "print(' '.join(g(c) for c in ['pt-br', 'pt_BR', 'en-us', 'pt', 'por', 'xx-yy', 'r']))")
        out = subprocess.run([str(sma_manager.venv_python()), "-c", code], cwd=str(sma_manager.SMA_DIR),
                             capture_output=True, text=True, timeout=60).stdout.split()
        self.assertEqual(out, ["por", "por", "eng", "por", "por", "und", "und"])
