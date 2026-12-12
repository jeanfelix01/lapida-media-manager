"""The suite also runs on the production host: it must never write to the real logs."""
import re
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))


class NoProductionLogWritesTests(unittest.TestCase):
    def test_app_is_imported_through_apptest(self):
        offenders = [p.name for p in TESTS.glob("test_*.py")
                     if re.search(r"^\s*import app as webapp", p.read_text(encoding="utf-8"), re.M)]
        self.assertEqual(offenders, [])

    def test_apptest_moves_logs_out_of_the_project(self):
        try:
            from apptest import webapp
        except unittest.SkipTest:
            self.skipTest("flask indisponivel")
        web = Path(webapp.WEB_DIR).resolve()
        for path in (webapp.AUTO_LOG_FILE, webapp.JOB_LOG_DIR):
            self.assertNotIn(web, Path(path).resolve().parents, path)


if __name__ == "__main__":
    unittest.main()
