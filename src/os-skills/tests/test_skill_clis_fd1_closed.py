#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Skill CLIs must exit 1, not 120, when fd 1 is closed after startup."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DRIVER = (
    "import os, runpy, sys\n"
    "sys.path.insert(0, os.path.dirname(sys.argv[1]))\n"
    "sys.argv = sys.argv[1:]\n"
    "os.close(1)\n"
    "runpy.run_path(sys.argv[0], run_name='__main__')\n"
)

# setup_env.py runs with --check so the test only exercises the stdout
# failure path and never creates or mutates a real environment.
# docker_prune_plan.py is covered by test_docker_prune_plan_fd1_closed.py.
CASES = (
    ("ai/qwenpaw-usage/scripts/check_heartbeat.py", ()),
    ("others/anolisa-guide/scripts/setup_env.py", ("--check",)),
)


@unittest.skipIf(os.name == "nt", "fd semantics differ on Windows")
class SkillClisFd1ClosedTests(unittest.TestCase):
    def test_fd1_closed_after_startup_exits_one(self):
        for rel, args in CASES:
            with self.subTest(script=rel):
                with tempfile.TemporaryDirectory() as tmp:
                    env = dict(os.environ, HOME=tmp)
                    result = subprocess.run(
                        [sys.executable, "-B", "-c", DRIVER, str(ROOT / rel), *args],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=60,
                        cwd=tmp,
                        env=env,
                    )
                stderr = result.stderr.decode("utf-8", "replace")
                self.assertEqual(result.returncode, 1, stderr)
                self.assertNotIn("Exception ignored", stderr)


if __name__ == "__main__":
    unittest.main()
