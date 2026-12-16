"""OpenClaw installer diagnostics tolerate a log disappearing during rotation."""
import contextlib
import importlib.util
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

INSTALLER = (
    Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
)


class OpenClawGatewayLogRotationTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("installer", INSTALLER)
        self.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.installer)
        temporary = tempfile.TemporaryDirectory(prefix="openclaw-log-")
        self.addCleanup(temporary.cleanup)
        self.log = Path(temporary.name) / "synthetic.log"
        self.args = SimpleNamespace(gateway_log=str(self.log), gateway_status_timeout=8)

    def diagnostics(self, *, journal=""):
        output = io.StringIO()
        with (
            contextlib.redirect_stdout(output),
            patch.object(
                self.installer, "run_command",
                return_value=subprocess.CompletedProcess([], 0, journal, ""),
            ),
        ):
            self.installer.print_gateway_logs(self.args)
        return output.getvalue()

    def test_log_rotated_between_discovery_and_open(self):
        self.log.write_text("fixture old log", encoding="utf-8")
        original_open = Path.open

        def rotate(path, *args, **kwargs):
            if path == self.log:
                path.rename(path.with_suffix(".rotated"))
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", rotate):
            self.assertEqual(self.diagnostics(), "")
        self.assertTrue(self.log.with_suffix(".rotated").is_file())

    def test_existing_log_tail_is_preserved(self):
        self.log.write_text("x" * 4300 + "fixture latest", encoding="utf-8")
        result = self.diagnostics()
        self.assertEqual(len(result.strip()), 4000)
        self.assertTrue(result.rstrip().endswith("fixture latest"))

    def test_missing_log_remains_quiet(self):
        self.assertEqual(self.diagnostics(), "")

    def test_journal_output_takes_precedence(self):
        self.log.write_text("file fixture", encoding="utf-8")
        self.assertEqual(self.diagnostics(journal="journal fixture"), "journal fixture\n")


if __name__ == "__main__":
    unittest.main()
