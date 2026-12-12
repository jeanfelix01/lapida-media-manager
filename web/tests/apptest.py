"""Import the Flask app for tests with its log files moved to a temp dir.

The suite also runs on the production host after each deploy; importing `app` directly made the
tests write their fake items (Andor, The Matrix...) into the real web/logs/automation.log."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import app as webapp  # noqa: E402
except ImportError as exc:  # Flask missing in this interpreter
    raise unittest.SkipTest(f"flask indisponivel: {exc}")

_LOGS = Path(tempfile.mkdtemp(prefix="mm-test-logs-"))
webapp.JOB_LOG_DIR = _LOGS / "jobs"
webapp.AUTO_LOG_FILE = _LOGS / "automation.log"
