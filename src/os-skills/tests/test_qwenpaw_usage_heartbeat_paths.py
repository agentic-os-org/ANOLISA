#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Path, JSON strictness, and directory-target tests for check_heartbeat.py."""

from __future__ import annotations

import importlib.util
import json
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


def _load():
    spec = importlib.util.spec_from_file_location("check_heartbeat_paths", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class HeartbeatPathAndJsonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspace = self.root / "workspaces" / "default"
        _write(self.workspace / "HEARTBEAT.md", "Check status.\n")
        _write(
            self.workspace / "agent.json",
            json.dumps({"heartbeat": {"enabled": True, "every": "30m", "target": "main"}}),
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_rejects_invalid_paths_traversal_and_control_chars(self):
        for bad_dir in ("", "   ", "bad\x00dir", "bad\ndir"):
            problems, _info = self.mod.check_heartbeat(bad_dir, "default")
            self.assertTrue(any("working_dir" in p for p in problems), (bad_dir, problems))

        for bad_agent in ("", "   ", ".", "..", "../escape", "a/b", "/etc", "bad\x00id", "bad\nid"):
            problems, _info = self.mod.check_heartbeat(str(self.root), bad_agent)
            self.assertTrue(any("agent_id" in p for p in problems), (bad_agent, problems))

        for bad_env in ("", "   ", ".", "..", "../outside.md", "/etc/passwd", "bad\x00.md", "bad\n.md"):
            problems, _info = self.mod.check_heartbeat(
                str(self.root), "default", {"QWENPAW_HEARTBEAT_FILE": bad_env}
            )
            self.assertTrue(
                any("QWENPAW_HEARTBEAT_FILE" in p for p in problems),
                (bad_env, problems),
            )

        res = subprocess.run(
            [sys.executable, str(SCRIPT), "--working-dir", str(self.root), "--agent-id", "../escape"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(res.returncode, 1)
        self.assertEqual(res.stderr, "")
        self.assertIn("agent_id", res.stdout)

    def test_rejects_duplicate_json_keys_non_finite_numbers_and_directories(self):
        agent_path = self.workspace / "agent.json"
        for payload, needle in (
            ('{"heartbeat": {"enabled": false}, "heartbeat": {"enabled": true}}', "duplicate"),
            ('{"heartbeat": {"enabled": true, "timeoutSeconds": NaN}}', "non-finite"),
            ('{"heartbeat": {"enabled": true, "timeoutSeconds": Infinity}}', "non-finite"),
        ):
            agent_path.write_text(payload, encoding="utf-8")
            problems, _info = self.mod.check_heartbeat(str(self.root), "default")
            self.assertTrue(any(needle in p for p in problems), (payload, problems))

        (self.workspace / "HEARTBEAT.md").unlink()
        (self.workspace / "HEARTBEAT.md").mkdir()
        agent_path.unlink()
        agent_path.mkdir()
        problems, _info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertTrue(any("HEARTBEAT.md is a directory" in p for p in problems), problems)
        self.assertTrue(any("agent.json is a directory" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()
