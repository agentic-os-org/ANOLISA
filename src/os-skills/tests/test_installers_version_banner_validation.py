#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Reject non-version output from successful installer runtime probes."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
CLAUDE = ROOT / "ai/install-claude-code/scripts/install-claude-code.sh"
HERMES = ROOT / "ai/install-hermes/scripts/install.sh"
OPENCLAW = ROOT / "ai/install-openclaw/scripts/install_openclaw.py"
BASH = shutil.which("bash") or "/bin/bash"


def _write_exec(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _extract_function(source: str, name: str) -> str:
    start = source.index(f"{name}() {{")
    return source[start : source.index("\n}", start) + 2]


@unittest.skipUnless(os.name == "posix" and Path(BASH).is_file(), "POSIX bash required")
class ClaudeNodeVersionBannerTests(unittest.TestCase):
    def _run(self, body: str) -> str:
        source = CLAUDE.read_text(encoding="utf-8")
        function = _extract_function(source, "node_version_ok")
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            bindir = home / "bin"
            _write_exec(bindir / "node", body)
            driver = (
                "set -euo pipefail\n"
                'command_exists() { command -v "$1" >/dev/null 2>&1; }\n'
                + function
                + "\nif node_version_ok; then echo OK; else echo REJECTED; fi\n"
            )
            result = subprocess.run(
                [BASH, "-c", driver],
                env={"HOME": str(home), "PATH": f"{bindir}:/usr/bin:/bin"},
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout.strip()

    def test_malformed_banners_are_rejected(self) -> None:
        for body in ('echo "v18.0garbage"\n', 'echo "v18.0.0 extra"\n'):
            with self.subTest(body=body):
                self.assertEqual(self._run(body), "REJECTED")

    def test_valid_and_old_versions_keep_existing_behavior(self) -> None:
        self.assertEqual(self._run('echo "v20.11.1"\n'), "OK")
        self.assertEqual(self._run('echo "v16.20.2"\n'), "REJECTED")


class OpenClawNpmVersionBannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location("install_openclaw_banner", OPENCLAW)
        cls.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.module)

    def test_non_version_stdout_is_not_a_usable_npm(self) -> None:
        for value in ("npm startup failed", "fixture"):
            with self.subTest(value=value), patch.object(
                self.module, "command_exists", return_value=True
            ), patch.object(self.module, "command_output", return_value=value):
                self.assertEqual(self.module.npm_probe(), (False, value))

    def test_version_stdout_is_accepted(self) -> None:
        with (
            patch.object(self.module, "command_exists", return_value=True),
            patch.object(self.module, "command_output", return_value="10.9.0"),
        ):
            self.assertEqual(self.module.npm_probe(), (True, "10.9.0"))


@unittest.skipUnless(os.name == "posix" and Path(BASH).is_file(), "POSIX bash required")
class HermesVersionBannerTests(unittest.TestCase):
    def _run_check_node(self, body: str) -> tuple[str, str]:
        source = HERMES.read_text(encoding="utf-8")
        function = _extract_function(source, "check_node")
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            bindir = home / "bin"
            _write_exec(bindir / "node", body)
            harness = (
                "set -e\n"
                'log_info() { echo "INFO:$*"; }; log_warn() { echo "WARN:$*"; };\n'
                'log_success() { echo "SUCCESS:$*"; }; log_error() { echo "ERROR:$*"; };\n'
                "INSTALL_NODE_CALLED=no; install_node() { INSTALL_NODE_CALLED=yes; }\n"
                + function
                + "\ncheck_node\n"
                'printf "STATE:HAS_NODE=%s INSTALL=%s\n" "$HAS_NODE" "$INSTALL_NODE_CALLED"\n'
            )
            result = subprocess.run(
                [BASH, "-c", harness],
                env={
                    "HOME": str(home),
                    "HERMES_HOME": str(home / ".hermes"),
                    "PATH": str(bindir),
                    "DISTRO": "ubuntu",
                    "NODE_VERSION": "22",
                    "HAS_NODE": "false",
                    "LC_ALL": "C",
                },
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            state = next(
                line for line in result.stdout.splitlines() if line.startswith("STATE:")
            )
            return result.stdout, state

    def test_non_version_node_banner_falls_through_to_install(self) -> None:
        output, state = self._run_check_node('echo "developer tools missing"\nexit 0\n')
        self.assertIn("WARN:Node.js on PATH is unusable", output)
        self.assertEqual(state, "STATE:HAS_NODE=false INSTALL=yes")

    def test_valid_node_banner_is_accepted(self) -> None:
        output, state = self._run_check_node('echo "v22.14.0"\n')
        self.assertIn("SUCCESS:Node.js v22.14.0 found", output)
        self.assertEqual(state, "STATE:HAS_NODE=true INSTALL=no")

    def test_non_version_python_banner_falls_through_to_uv_install(self) -> None:
        source = HERMES.read_text(encoding="utf-8")
        function = _extract_function(source, "check_python")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home, bindir = root / "home", root / "bin"
            home.mkdir()
            bindir.mkdir()
            bad_py = root / "bad-python"
            good_py = root / "good-python"
            _write_exec(
                bad_py,
                'if [ "$1" = "-c" ]; then exit 0; fi\necho "Python missing"\nexit 0\n',
            )
            _write_exec(
                good_py,
                'if [ "$1" = "-c" ]; then exit 0; fi\necho "Python 3.11.12"\nexit 0\n',
            )
            flag = root / "installed"
            uv = bindir / "uv"
            _write_exec(
                uv,
                f'if [ "$1" = "python" ] && [ "$2" = "find" ]; then\n'
                f'  if [ -f "{flag}" ]; then echo "{good_py}"; else echo "{bad_py}"; fi\n'
                "  exit 0\nfi\n"
                'if [ "$1" = "python" ] && [ "$2" = "install" ]; then\n'
                f'  : > "{flag}"; exit 0\nfi\nexit 90\n',
            )
            harness = (
                "set -e\n"
                'log_info() { echo "INFO:$*"; }; log_warn() { echo "WARN:$*"; };\n'
                'log_success() { echo "SUCCESS:$*"; }; log_error() { echo "ERROR:$*"; };\n'
                + function
                + "\ncheck_python\n"
                'printf "STATE:PYTHON_PATH=%s VERSION=%s\n" "$PYTHON_PATH" "$PYTHON_FOUND_VERSION"\n'
            )
            result = subprocess.run(
                [BASH, "-c", harness],
                env={
                    "HOME": str(home),
                    "PATH": str(bindir),
                    "DISTRO": "ubuntu",
                    "PYTHON_VERSION": "3.11",
                    "UV_CMD": str(uv),
                    "LC_ALL": "C",
                },
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("WARN:Python candidate at", result.stdout)
            self.assertIn("SUCCESS:Python installed: Python 3.11.12", result.stdout)
            self.assertIn(
                f"STATE:PYTHON_PATH={good_py} VERSION=Python 3.11.12", result.stdout
            )


if __name__ == "__main__":
    unittest.main()
