#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for qwenpaw-usage heartbeat path component validation."""

from __future__ import annotations

import importlib.util
import os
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
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class HeartbeatPathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load()

    def test_single_path_component_accepts_plain_names_and_rejects_traversal(self):
        for value in ("default", "agent-1", "CHECK.md", "a b"):
            with self.subTest(value=value):
                self.assertTrue(self.mod._is_single_path_component(value), value)
        for value in (
            "",
            ".",
            "..",
            "../escaped",
            "..\\escaped",
            "a/b",
            "a\\b",
            "/tmp",
            "C:\\x",
            "a\x00b",
            None,
            7,
        ):
            with self.subTest(value=value):
                self.assertFalse(self.mod._is_single_path_component(value), value)

    def test_validate_workspace_inputs_reports_both_invalid_values(self):
        problems = self.mod._validate_workspace_inputs("../escaped", "../HEARTBEAT.md")
        self.assertEqual(len(problems), 2)
        self.assertIn("--agent-id", problems[0])
        self.assertIn("QWENPAW_HEARTBEAT_FILE", problems[1])
        self.assertEqual(self.mod._validate_workspace_inputs("default", "CHECK.md"), [])

    def test_workspace_paths_stay_under_workspaces(self):
        workspace, heartbeat, agent_json = self.mod._workspace_paths(
            "/root", "default", "CHECK.md"
        )
        self.assertEqual(workspace, os.path.join("/root", "workspaces", "default"))
        self.assertEqual(heartbeat, os.path.join(workspace, "CHECK.md"))
        self.assertEqual(agent_json, os.path.join(workspace, "agent.json"))

    def test_check_heartbeat_rejects_invalid_inputs_without_paths(self):
        problems, info = self.mod.check_heartbeat(
            "/root", "../escaped", {"QWENPAW_HEARTBEAT_FILE": "HEARTBEAT.md"}
        )
        self.assertTrue(any("--agent-id" in p for p in problems), problems)
        self.assertIsNone(info["workspace"])
        self.assertIsNone(info["heartbeat_file"])
        self.assertIsNone(info["agent_json"])


if __name__ == "__main__":
    unittest.main()
