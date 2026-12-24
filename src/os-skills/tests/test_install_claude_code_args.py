#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for CLI argument handling in install-claude-code.sh."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-claude-code"
    / "scripts"
    / "install-claude-code.sh"
)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "bash required")
class ClaudeCodeArgsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="claude-args-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.sentinel = self.root / "invoked.log"

        for tool in ("bash", "env"):
            (self.bin / tool).symlink_to(shutil.which(tool))

        for tool in ("curl", "wget", "apt-get", "dpkg-query", "dnf", "yum", "rpm", "sudo", "node", "npm"):
            stub = self.bin / tool
            stub.write_text(
                f'#!/bin/sh\necho "{tool} $*" >> "{self.sentinel}"\nexit 99\n',
                encoding="utf-8",
            )
            stub.chmod(0o755)

    def _run(self, *args: str, minimal_path: bool = False) -> subprocess.CompletedProcess:
        path = str(self.bin) if not minimal_path else ""
        bash = shutil.which("bash")
        return subprocess.run(
            [bash, str(SCRIPT), *args],
            env={"HOME": str(self.home), "PATH": path, "LC_ALL": "C"},
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def _assert_no_side_effects(self) -> None:
        self.assertFalse(
            self.sentinel.exists(),
            f"installer ran external commands: {self.sentinel.read_text(encoding='utf-8') if self.sentinel.exists() else ''}",
        )
        self.assertEqual(list(self.home.iterdir()), [], "HOME must stay untouched")

    def test_help_flags_print_usage_and_exit_zero_without_running(self) -> None:
        for args in (("-h",), ("--help",), ("--config", "--help"), ("--skip-tokenless", "--help")):
            with self.subTest(args=args):
                res = self._run(*args, minimal_path=True)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertEqual(res.stderr, "")
                self.assertIn("Usage:", res.stdout)
                self.assertIn("--config", res.stdout)
                self.assertIn("--skip-tokenless", res.stdout)
                self.assertIn("-h, --help", res.stdout)
                self.assertNotIn("Claude Code Installer for Linux", res.stdout)
                self._assert_no_side_effects()

    def test_unknown_options_fail_with_exit_2_without_running(self) -> None:
        for args in (
            ("--skip-tokenles",),
            ("--unknown",),
            ("-x",),
            ("--config=true",),
            ("--unknown", "--help"),
        ):
            with self.subTest(args=args):
                res = self._run(*args)
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                self.assertEqual(res.stdout, "")
                self.assertIn("Unknown option:", res.stderr)
                self.assertIn("Usage:", res.stderr)
                self._assert_no_side_effects()

    def test_unexpected_positional_arguments_fail_with_exit_2_without_running(self) -> None:
        for args in (
            ("extra",),
            ("",),
            ("--", "extra"),
            ("--", "--help"),
        ):
            with self.subTest(args=args):
                res = self._run(*args)
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                self.assertEqual(res.stdout, "")
                self.assertIn("Unexpected argument:", res.stderr)
                self.assertIn("Usage:", res.stderr)
                self._assert_no_side_effects()

    def test_end_of_options_marker_without_positionals_runs_normally(self) -> None:
        for tool in ("apt-get", "dpkg-query", "dnf", "yum", "sudo"):
            (self.bin / tool).unlink()
        for tool in ("mkdir", "chmod", "grep", "sed"):
            (self.bin / tool).symlink_to(shutil.which(tool))
        for tool in ("git", "tar", "gzip", "rpm"):
            stub = self.bin / tool
            stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            stub.chmod(0o755)
        (self.bin / "curl").write_text(
            '#!/bin/sh\nmkdir -p "$HOME/.local/bin"\n'
            'printf \'#!/bin/sh\\necho "fake-claude 1.0.0"\\n\' > "$HOME/.local/bin/claude"\n'
            'chmod +x "$HOME/.local/bin/claude"\n',
            encoding="utf-8",
        )
        (self.bin / "curl").chmod(0o755)

        res = self._run("--skip-tokenless", "--")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("Done! Run 'claude' to get started.", res.stdout)


if __name__ == "__main__":
    unittest.main()
