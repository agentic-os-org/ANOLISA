#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests requiring a successful stdout probe for OpenClaw Node.js version checks."""

from __future__ import annotations

import argparse
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
SPEC = importlib.util.spec_from_file_location("install_openclaw_node_probe", SCRIPT)
INSTALLER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INSTALLER)


def _write_exec(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)


class OpenClawNodeProbeTests(unittest.TestCase):
    def test_node_major_rejects_nonzero_exit_and_stderr_only_output(self) -> None:
        cases = [
            ("nonzero_stdout", 1, "22\n", ""),
            ("nonzero_stderr", 1, "", "22\n"),
            ("zero_stderr_only", 0, "", "22\n"),
            ("non_integer", 0, "22.1\n", ""),
            ("empty_stdout", 0, "\n", ""),
        ]
        for label, status, stdout, stderr in cases:
            with self.subTest(label=label):
                completed = subprocess.CompletedProcess(["node"], status, stdout, stderr)
                with patch.object(INSTALLER.subprocess, "run", return_value=completed):
                    self.assertEqual(INSTALLER.node_major(), 0)

    def test_node_major_accepts_zero_exit_stdout_with_stderr_warning(self) -> None:
        completed = subprocess.CompletedProcess(["node"], 0, "22\n", "warning: notice\n")
        with patch.object(INSTALLER.subprocess, "run", return_value=completed):
            self.assertEqual(INSTALLER.node_major(), 22)

    @unittest.skipUnless(os.name == "posix", "POSIX executable stubs are required")
    def test_precheck_fails_when_node_probe_fails_or_writes_only_stderr(self) -> None:
        cases = [
            ("nonzero_stdout", "echo 22\nexit 1"),
            ("nonzero_stderr", "echo 22 >&2\nexit 1"),
            ("zero_stderr_only", "echo 22 >&2\nexit 0"),
        ]
        for label, node_body in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                bindir = Path(tmp)
                _write_exec(bindir / "node", node_body)
                _write_exec(bindir / "npm", "echo 10.9.0")
                _write_exec(bindir / "openclaw", "echo 2026.12")
                env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}
                result = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPT),
                        "--precheck-only",
                        "--no-install-node",
                        "--skip-gateway",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("major=0", result.stdout)
                self.assertNotIn("Dependency precheck passed.", result.stdout)

    @unittest.skipUnless(os.name == "posix", "POSIX executable stubs are required")
    def test_precheck_reports_the_major_it_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp)
            _write_exec(
                bindir / "node",
                'if [ "$1" = "--version" ]; then echo v22; exit 0; fi\n'
                'if [ -f "$PROBE_LOG" ]; then echo 18; else echo 22; fi\n'
                'echo probe >> "$PROBE_LOG"',
            )
            _write_exec(bindir / "openclaw", "echo 2026.12")
            _write_exec(bindir / "npm", "echo 10.9.0")
            log = bindir / "calls"
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--precheck-only", "--no-install-node",
                 "--skip-gateway"],
                env={**os.environ, "PATH": tmp, "PROBE_LOG": str(log)},
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("major=22", result.stdout)
            self.assertEqual(log.read_text().splitlines(), ["probe"])

    def test_ensure_node_and_npm_rejects_failed_probe(self) -> None:
        args = argparse.Namespace(no_install_node=True, dry_run=False)
        completed = subprocess.CompletedProcess(["node"], 1, "22\n", "")
        with (
            patch.object(INSTALLER, "command_exists", return_value=True),
            patch.object(INSTALLER.subprocess, "run", return_value=completed),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as ctx:
                INSTALLER.ensure_node_and_npm(args)
        self.assertIn("Node.js v22+ and npm are required.", str(ctx.exception))

    @unittest.skipUnless(os.name == "posix", "POSIX executable stubs are required")
    def test_precheck_rejects_broken_npm_probe_without_install_node(self) -> None:
        cases = [
            ("nonzero_stdout", "echo 10.9.0\nexit 1"),
            ("nonzero_stderr", "echo 'npm startup failed' >&2\nexit 1"),
            ("zero_blank_stdout", "exit 0"),
        ]
        for label, npm_body in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                bindir = Path(tmp)
                _write_exec(bindir / "node", 'if [ "$1" = "-p" ]; then echo 22; else echo v22.9.0; fi')
                _write_exec(bindir / "npm", npm_body)
                _write_exec(bindir / "openclaw", "echo 2026.12")
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "--precheck-only", "--no-install-node",
                     "--skip-gateway"],
                    env={**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"},
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("npm --version", result.stdout)
                self.assertNotIn("Dependency precheck passed.", result.stdout)

    @unittest.skipUnless(os.name == "posix", "POSIX executable stubs are required")
    def test_precheck_accepts_npm_version_with_stderr_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp)
            _write_exec(bindir / "node", 'if [ "$1" = "-p" ]; then echo 22; else echo v22.9.0; fi')
            _write_exec(bindir / "npm", "echo 10.9.0\necho 'npm warn' >&2\nexit 0")
            _write_exec(bindir / "openclaw", "echo 2026.12")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--precheck-only", "--no-install-node",
                 "--skip-gateway"],
                env={**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"},
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Dependency precheck passed.", result.stdout)

    def test_ensure_node_and_npm_rejects_broken_npm_probe(self) -> None:
        args = argparse.Namespace(no_install_node=True, dry_run=False)

        def probe(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            if Path(cmd[0]).name == "npm":
                return subprocess.CompletedProcess(cmd, 1, "10.9.0\n", "npm startup failed")
            return subprocess.CompletedProcess(cmd, 0, "22\n", "")

        with (
            patch.object(INSTALLER, "command_exists", return_value=True),
            patch.object(INSTALLER.subprocess, "run", side_effect=probe),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as ctx:
                INSTALLER.ensure_node_and_npm(args)
        self.assertIn("Node.js v22+ and npm are required.", str(ctx.exception))

    def test_ensure_node_and_npm_accepts_npm_version_with_stderr_warning(self) -> None:
        args = argparse.Namespace(no_install_node=True, dry_run=False)

        def probe(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            if Path(cmd[0]).name == "npm":
                return subprocess.CompletedProcess(cmd, 0, "10.9.0\n", "npm warn\n")
            return subprocess.CompletedProcess(cmd, 0, "22\n", "")

        output = io.StringIO()
        with (
            patch.object(INSTALLER, "command_exists", return_value=True),
            patch.object(INSTALLER.subprocess, "run", side_effect=probe),
            redirect_stdout(output),
        ):
            INSTALLER.ensure_node_and_npm(args)
        self.assertIn("[OK] Node.js/npm requirement satisfied", output.getvalue())


if __name__ == "__main__":
    unittest.main()
