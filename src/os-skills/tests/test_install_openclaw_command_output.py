# SPDX-License-Identifier: Apache-2.0
"""Keep successful installer command output separate from warnings."""

import importlib.util
import os
import subprocess
import tempfile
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

    def test_subprocess_uses_utf8_replace_decoding_kwargs(self):
        command = ["openclaw", "--version"]
        result = subprocess.CompletedProcess(command, 0, "1.2.3\n", "")
        with patch.object(INSTALLER.subprocess, "run", return_value=result) as run_mock:
            self.assertEqual(INSTALLER.command_output(command), "1.2.3")
        kwargs = run_mock.call_args.kwargs
        self.assertTrue(kwargs.get("capture_output"), "command_output must capture output streams")
        self.assertTrue(kwargs.get("text"), "command_output must decode streams as text")
        self.assertEqual(kwargs.get("encoding"), "utf-8", "command_output must decode as UTF-8")
        self.assertEqual(kwargs.get("errors"), "replace", "command_output must replace invalid UTF-8 bytes")

    @unittest.skipUnless(os.name == "posix", "POSIX executable stubs are required")
    def test_non_utf8_stdout_and_stderr_are_decoded_with_replacement(self):
        """Non-UTF-8 bytes from version/diagnostic probes must decode with U+FFFD instead of raising."""
        with tempfile.TemporaryDirectory(prefix="openclaw-cmd-out-") as tmp:
            stub = Path(tmp) / "emit-bad-bytes"
            stub.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "fail" ]; then\n'
                "  printf 'err-\\377\\376-tail\\n' >&2\n"
                "  exit 1\n"
                "fi\n"
                "printf 'ver-\\377\\376-ok\\n'\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            self.assertEqual(INSTALLER.command_output([str(stub)]), "ver-\ufffd\ufffd-ok")
            self.assertEqual(INSTALLER.command_output([str(stub), "fail"]), "err-\ufffd\ufffd-tail")

    def test_successful_command_output_requires_zero_exit_and_stdout(self):
        cases = (
            ("zero-stdout-and-stderr", 0, "v22.14.0\n", "warning: experimental\n", "v22.14.0"),
            ("zero-stderr-only", 0, "", "22\n", ""),
            ("nonzero-stdout", 1, "22\n", "", ""),
            ("nonzero-stderr", 1, "", "22\n", ""),
            ("nonzero-both", 127, "22\n", "missing shared library\n", ""),
        )
        command = ["node", "-p", "Number(process.versions.node.split('.')[0])"]
        for label, status, stdout, stderr, expected in cases:
            with self.subTest(case=label):
                result = subprocess.CompletedProcess(command, status, stdout, stderr)
                with patch.object(INSTALLER.subprocess, "run", return_value=result):
                    self.assertEqual(INSTALLER.successful_command_output(command), expected)

    def test_successful_command_output_handles_oserror_and_timeout(self):
        command = ["node", "--version"]
        errors = (PermissionError("permission denied"), OSError("exec format error"), subprocess.TimeoutExpired(command, 8))
        for exc in errors:
            with self.subTest(exc=type(exc).__name__):
                with patch.object(INSTALLER.subprocess, "run", side_effect=exc):
                    self.assertEqual(INSTALLER.successful_command_output(command), "")
                    self.assertEqual(INSTALLER.command_output(command), "")


if __name__ == "__main__":
    unittest.main()
