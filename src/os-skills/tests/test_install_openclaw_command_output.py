# SPDX-License-Identifier: Apache-2.0
"""Keep successful installer command output separate from warnings."""

import importlib.util
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
SPEC = importlib.util.spec_from_file_location("install_openclaw", SCRIPT)
INSTALLER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INSTALLER)


class CommandOutputTest(unittest.TestCase):
    def invoke(self, status, stdout, stderr):
        command = ["openclaw", "--version"]
        result = subprocess.CompletedProcess(command, status, stdout, stderr)
        with patch.object(INSTALLER.subprocess, "run", return_value=result):
            return INSTALLER.command_output(command)

    def test_success_without_stdout_ignores_warning(self):
        self.assertEqual(self.invoke(0, "", "warning: deprecated setting"), "")

    def test_success_with_stdout_keeps_version(self):
        self.assertEqual(self.invoke(0, "1.2.3\n", "warning: deprecated setting"), "1.2.3")

    def test_failure_without_stdout_keeps_diagnostic(self):
        self.assertEqual(self.invoke(1, "", "failed to start\n"), "failed to start")

    def test_missing_command_has_no_output(self):
        with patch.object(INSTALLER.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(INSTALLER.command_output(["openclaw", "--version"]), "")


if __name__ == "__main__":
    unittest.main()
