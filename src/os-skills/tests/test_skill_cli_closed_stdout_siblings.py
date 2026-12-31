#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Closed stdout must report an error and exit 1 for remaining skill CLIs."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECK_HEARTBEAT = ROOT / "ai" / "qwenpaw-usage" / "scripts" / "check_heartbeat.py"
DOCKER_PRUNE_PLAN = ROOT / "devops" / "docker-admin" / "scripts" / "docker_prune_plan.py"


@unittest.skipIf(os.name == "nt", "pipe semantics differ on Windows")
class SkillCliClosedStdoutSiblingTests(unittest.TestCase):
    def setUp(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.root = Path(tmpdir.name)

    def run_closed_stdout(self, script, args=(), env=None, cwd=None):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            return subprocess.run(
                [sys.executable, "-B", str(script), *args],
                stdout=write_fd,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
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

    def test_check_heartbeat_help_reports_closed_stdout(self):
        result = self.run_closed_stdout(CHECK_HEARTBEAT, ("--help",))
        self.assert_reported(result, "heartbeat report")

    def test_check_heartbeat_report_reports_closed_stdout(self):
        env = dict(os.environ, QWENPAW_WORKING_DIR=str(self.root), PYTHONDONTWRITEBYTECODE="1")
        result = self.run_closed_stdout(CHECK_HEARTBEAT, env=env)
        self.assert_reported(result, "heartbeat report")

    def test_docker_prune_plan_help_reports_closed_stdout(self):
        result = self.run_closed_stdout(DOCKER_PRUNE_PLAN, ("--help",))
        self.assert_reported(result, "prune plan")

    def test_docker_prune_plan_output_reports_closed_stdout(self):
        result = self.run_closed_stdout(DOCKER_PRUNE_PLAN, ("--until", "24h"))
        self.assert_reported(result, "prune plan")


if __name__ == "__main__":
    unittest.main()
