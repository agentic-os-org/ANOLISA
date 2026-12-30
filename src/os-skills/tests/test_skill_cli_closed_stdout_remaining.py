#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Closed stdout must report an error and exit 1 instead of a shutdown traceback."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KERNEL_VALIDATE = ROOT / "devops" / "kernel-dev" / "scripts" / "validate-docs.py"
SETUP_ENV = ROOT / "others" / "anolisa-guide" / "scripts" / "setup_env.py"
INSTALL_OPENCLAW = ROOT / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"

KERNEL_DOCS = {
    "troubleshooting.md": ("mokutil --disable-validation",),
    "module-signing.md": (
        "Change Secure Boot state",
        "scripts/sign-file",
        "mokutil --revoke-import",
    ),
    "build-performance.md": (
        "ccache --clear",
        "mkdir -p ~/.distcc",
        'CC="distcc gcc"',
    ),
}


@unittest.skipIf(os.name == "nt", "pipe semantics differ on Windows")
class SkillCliClosedStdoutRemainingTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.root = Path(tmpdir.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def run_closed_stdout(self, script, args=(), env=None, cwd=None):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            return subprocess.run(
                [sys.executable, "-B", str(script), *args],
                stdin=subprocess.DEVNULL,
                stdout=write_fd,
                stderr=subprocess.PIPE,
                env=env,
                cwd=cwd,
                timeout=30,
            )
        finally:
            os.close(write_fd)

    def assert_reported(self, result, expected):
        stderr = result.stderr.decode("utf-8", "replace")
        self.assertEqual(result.returncode, 1, stderr)
        self.assertIn("error: cannot write " + expected, stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn("Exception ignored", stderr)

    def test_kernel_dev_validate_docs_write_failure_exits_one(self):
        skill = self.root / "kernel-dev"
        (skill / "scripts").mkdir(parents=True)
        shutil.copy2(KERNEL_VALIDATE, skill / "scripts" / "validate-docs.py")
        docs = skill / "docs"
        docs.mkdir()
        for name, required in KERNEL_DOCS.items():
            (docs / name).write_text("\n".join(required), encoding="utf-8")
        result = self.run_closed_stdout(skill / "scripts" / "validate-docs.py")
        self.assert_reported(result, "kernel-dev docs validation result")

    def test_kernel_dev_validate_docs_help_write_failure_exits_one(self):
        result = self.run_closed_stdout(KERNEL_VALIDATE, ("--help",))
        self.assert_reported(result, "kernel-dev docs validation result")

    def test_setup_env_check_write_failure_exits_one(self):
        env = dict(os.environ, HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        result = self.run_closed_stdout(SETUP_ENV, ("--check",), env=env, cwd=self.home)
        self.assert_reported(result, "environment status")

    def test_setup_env_help_write_failure_exits_one(self):
        result = self.run_closed_stdout(SETUP_ENV, ("--help",))
        self.assert_reported(result, "environment status")

    def test_install_openclaw_precheck_write_failure_exits_one(self):
        env = dict(os.environ, HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        result = self.run_closed_stdout(
            INSTALL_OPENCLAW,
            (
                "--precheck-only",
                "--skip-install-openclaw",
                "--skip-gateway",
                "--billing",
                "payg",
            ),
            env=env,
            cwd=self.home,
        )
        self.assert_reported(result, "installer output")

    def test_install_openclaw_help_write_failure_exits_one(self):
        result = self.run_closed_stdout(INSTALL_OPENCLAW, ("--help",))
        self.assert_reported(result, "installer output")


if __name__ == "__main__":
    unittest.main()
