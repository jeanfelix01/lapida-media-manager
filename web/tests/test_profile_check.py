"""Checkup dos perfis contra sma-h264/padrao.ini (issue #8)."""
import contextlib
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sickbeard"))

import profile_check as pc  # noqa: E402
import run_sma_series as runner  # noqa: E402

REPO_PROFILE = pc.CONFIG_DIR / "autoProcess.cpu.ini"


def _old_cpu_profile(text: str) -> str:
    """O perfil cpu antigo achado numa instalação: descartava legenda pt do tipo imagem."""
    return (text.replace("embed-image-subs = True", "embed-image-subs = False")
                .replace("codec-image-based = dvd_subtitle, hdmv_pgs_subtitle", "codec-image-based = ")
                .replace("embed-only-internal-subs = False", "embed-only-internal-subs = True"))


class StandardTests(unittest.TestCase):
    def test_repo_profiles_follow_standard(self):
        result = pc.check_dir(pc.CONFIG_DIR)
        self.assertEqual(result, {}, "\n" + pc.report(result))

    def test_standard_covers_the_keys_that_broke_dogville(self):
        sub = pc.load_standard()["Subtitle"]
        self.assertEqual(sub["embed-image-subs"], "True")
        self.assertIn("dvd_subtitle", sub["codec-image-based"])
        self.assertEqual(sub["embed-only-internal-subs"], "False")

    def test_platform_and_machine_keys_are_left_out(self):
        std = pc.load_standard()
        self.assertNotIn("Video", std)
        self.assertNotIn("ffmpeg", std["Converter"])
        self.assertNotIn("channel-bitrate", std["Audio"])


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.text = REPO_PROFILE.read_text(encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, text, newline="\n"):
        path = self.tmp / name
        path.write_bytes(text.replace("\r\n", "\n").replace("\n", newline).encode("utf-8"))
        return path

    def test_old_profile_is_flagged(self):
        ini = self.write("autoProcess.cpu.ini", _old_cpu_profile(self.text))
        keys = {(d.section, d.key) for d in pc.check_profile(ini)}
        self.assertEqual(keys, {("Subtitle", "embed-image-subs"), ("Subtitle", "codec-image-based"),
                                ("Subtitle", "embed-only-internal-subs")})

    def test_languages_only_need_to_contain_standard(self):
        anime = self.write("autoProcess.anime.ini", self.text.replace("[Subtitle]\ncodec = srt, subrip\nlanguages = por",
                                                                      "[Subtitle]\ncodec = srt, subrip\nlanguages = por, eng, jpn"))
        self.assertEqual(pc.check_profile(anime), [])
        eng = self.write("autoProcess.eng.ini", self.text.replace("[Subtitle]\ncodec = srt, subrip\nlanguages = por",
                                                                  "[Subtitle]\ncodec = srt, subrip\nlanguages = eng"))
        self.assertEqual([(d.section, d.key) for d in pc.check_profile(eng)], [("Subtitle", "languages")])

    def test_spacing_and_bool_case_do_not_matter(self):
        ini = self.write("autoProcess.cpu.ini", self.text.replace("codec-image-based = dvd_subtitle, hdmv_pgs_subtitle",
                                                                  "codec-image-based = dvd_subtitle,hdmv_pgs_subtitle ")
                                                         .replace("embed-image-subs = True", "embed-image-subs = true"))
        self.assertEqual(pc.check_profile(ini), [])

    def test_fix_changes_only_divergent_keys_and_keeps_crlf(self):
        ini = self.write("autoProcess.cpu.ini", _old_cpu_profile(self.text)
                         .replace("sanitize-disposition = default\n", "")  # chave ausente
                         + "; comentário do usuário\n", newline="\r\n")
        before = ini.read_bytes()
        divs = pc.check_profile(ini)
        self.assertIn(("Metadata", "sanitize-disposition"), {(d.section, d.key) for d in divs})
        backup = pc.fix_profile(ini, divs, backup_dir=self.tmp / "bk")
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(pc.check_profile(ini), [])
        after = ini.read_bytes()
        self.assertNotIn(b"\n", after.replace(b"\r\n", b""))
        self.assertIn("; comentário do usuário".encode("utf-8"), after)
        # Tirando a chave que faltava, o resultado é o perfil do repositório (com o comentário).
        expected = (self.text + "; comentário do usuário\n").replace("\n", "\r\n").encode("utf-8")
        self.assertEqual(sorted(l.rstrip() for l in after.splitlines()), sorted(l.rstrip() for l in expected.splitlines()))

    def test_cli_fix(self):
        self.write("autoProcess.cpu.ini", _old_cpu_profile(self.text))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pc.main(["--config-dir", str(self.tmp)]), 1)
            self.assertEqual(pc.main(["--config-dir", str(self.tmp), "--fix"]), 0)
        self.assertIn("Perfis padronizados.", out.getvalue())
        self.assertTrue(any((self.tmp / "_backup_padrao").iterdir()))


class RunnerRefusesTests(unittest.TestCase):
    """O runner para antes de baixar qualquer coisa se o perfil estiver fora do padrão."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = self.tmp / "config"
        self.cfg.mkdir()
        text = REPO_PROFILE.read_text(encoding="utf-8")
        (self.cfg / "autoProcess.qsv.fast.ini").write_text(text, encoding="utf-8")
        (self.cfg / "autoProcess.cpu.ini").write_text(_old_cpu_profile(text), encoding="utf-8")
        self.sma = self.tmp / "sma"
        self.sma.mkdir()
        (self.sma / "manual.py").write_text("", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_main(self, *extra):
        argv = ["run_sma_series.py", "--origin-path", str(self.tmp / "nada"), "--work-dir", str(self.tmp / "w"),
                "--config", str(self.cfg / "autoProcess.qsv.fast.ini"), "--sma-root", str(self.sma),
                "--python", sys.executable, "--platform-target", "cpu", *extra]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(runner, "iter_videos", side_effect=AssertionError("não devia listar arquivos")):
            code = runner.main()
        return code, out.getvalue()

    def test_composed_mode_checks_the_full_profile(self):
        args = runner.build_parser(self.tmp).parse_args(
            ["--config", str(self.cfg / "autoProcess.qsv.fast.ini"), "--platform-target", "cpu", "--mode", "video+audio"])
        used, full = runner.resolve_profiles(args, composed_dir=self.tmp / "composed")
        self.assertNotEqual(used, full)
        self.assertEqual(full, (self.cfg / "autoProcess.cpu.ini").resolve())

    def test_divergent_profile_stops_before_any_work(self):
        code, out = self.run_main("--mode", "full")
        self.assertEqual(code, 1)
        self.assertIn("perfil fora do padrao: autoProcess.cpu.ini", out)
        self.assertIn("embed-image-subs", out)
        self.assertFalse((self.tmp / "w").exists())


if __name__ == "__main__":
    unittest.main()


class PanelEndpointTests(unittest.TestCase):
    """/api/profiles/check e /fix no painel (#9: o módulo carregado pelo caminho quebrava a dataclass)."""

    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from apptest import webapp
        self.webapp = webapp
        self.client = webapp.app.test_client()
        self.tmp = Path(tempfile.mkdtemp())
        text = REPO_PROFILE.read_text(encoding="utf-8")
        (self.tmp / "autoProcess.qsv.fast.ini").write_text(text, encoding="utf-8")
        (self.tmp / "autoProcess.cpu.ini").write_text(_old_cpu_profile(text), encoding="utf-8")
        patch = mock.patch.object(webapp, "PROFILES_DIR", self.tmp)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_check_lists_divergent_profile(self):
        d = self.client.get("/api/profiles/check").get_json()
        self.assertNotIn("error", d)
        self.assertFalse(d["ok"])
        self.assertEqual(list(d["profiles"]), ["autoProcess.cpu.ini"])
        self.assertTrue(any("embed-image-subs" in x for x in d["profiles"]["autoProcess.cpu.ini"]))

    def test_fix_standardizes(self):
        d = self.client.post("/api/profiles/fix", json={}).get_json()
        self.assertTrue(d["ok"], d)
        self.assertEqual(len(d["backups"]), 1)
        self.assertTrue(self.client.get("/api/profiles/check").get_json()["ok"])
