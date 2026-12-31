#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""The heartbeat checker rejects abbreviated options and reports a closed stdout."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "qwenpaw-usage"
    / "scripts"
    / "check_heartbeat.py"
)
SKILL = Path(__file__).resolve().parents[1] / "ai" / "qwenpaw-usage" / "SKILL.md"


class HeartbeatCliStrictTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        workspace = self.root / "workspaces" / "default"
        workspace.mkdir(parents=True)
        (workspace / "HEARTBEAT.md").write_text("- check mail\n", encoding="utf-8")
        (workspace / "agent.json").write_text(
            json.dumps({"heartbeat": {"enabled": True, "every": "1h"}}),
            encoding="utf-8",
        )

    def run_cli(self, *args):
        env = dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root))
        env.pop("QWENPAW_WORKING_DIR", None)
        env.pop("QWENPAW_HEARTBEAT_FILE", None)
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_full_option_names_are_accepted(self):
        result = self.run_cli("--working-dir", str(self.root), "--agent-id", "default")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Heartbeat is enabled", result.stdout)

    def test_abbreviated_options_are_rejected(self):
        for option in ("--agent", "--aging", "--work"):
            with self.subTest(option=option):
                result = self.run_cli(option, "default")
                self.assertEqual(result.returncode, 2)
                self.assertIn("unrecognized arguments", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_closed_stdout_is_reported_with_status_one(self):
        env = dict(os.environ, HOME=str(self.root), USERPROFILE=str(self.root))
        env.pop("QWENPAW_WORKING_DIR", None)
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
            cwd=self.root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        proc.stdout.close()
        stderr = proc.stderr.read()
        proc.stderr.close()
        status = proc.wait(timeout=30)
        self.assertEqual(status, 1)
        self.assertIn("cannot write heartbeat report", stderr)

    def test_skill_documents_the_option_contract(self):
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn("缩写不会被接受", text)
        self.assertIn("状态 1", text)


if __name__ == "__main__":
    unittest.main()
