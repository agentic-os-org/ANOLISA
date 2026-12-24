#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for qwenpaw-usage/scripts/check_heartbeat.py.

The checker validates the documented heartbeat contract: HEARTBEAT.md in
the agent workspace, agent.json heartbeat.enabled=true, every as a
duration or 5-field cron, target main/last/inbox, timeoutSeconds 1..3600,
and activeHours HH:MM. It must stay read-only and report why heartbeat
will not run.

Parsing follows QwenPaw's own heartbeat code: the day-of-week field
accepts numeric cron characters or a single named day/range, target is a
plain string that falls back to main, timeoutSeconds is coerced like the
config model, and activeHours values QwenPaw cannot parse disable the
window instead of failing the run.
"""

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
    spec = importlib.util.spec_from_file_location("check_heartbeat", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class CheckerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspaces" / "default"
        _write(self.workspace / "HEARTBEAT.md", "- check mail\n")
        self.set_heartbeat({"enabled": True, "every": "1h"})

    def set_heartbeat(self, heartbeat):
        _write(
            self.workspace / "agent.json",
            json.dumps({"heartbeat": heartbeat}),
        )

    def test_parse_every_accepts_durations_and_cron(self):
        for value, expected in (("30m", 1800), ("1h", 3600), ("1h30m", 5400),
                                ("90s", 90), ("2h30m15s", 9015)):
            self.assertEqual(self.mod._parse_every(value), (expected, None))
        for value in ("0 9 * * *", "*/15 * * * *", "30 8 * * 1-5", "0 0 * * mon",
                      "0 9 * * mon-fri", "0 9 * * mon/2"):
            self.assertEqual(self.mod._parse_every(value), (None, None))
        for value in ("", "0m", "1d", "1h30", "abc", "0 9 * *", "0 9 * * bad",
                      "0 9 * * mon,wed", "0 9 * * mon,", "0 9 * * 1-5bad", 30):
            seconds, error = self.mod._parse_every(value)
            self.assertIsNone(seconds, value)
            self.assertIsNotNone(error, value)

    def test_valid_workspace_has_no_problems(self):
        problems, info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertEqual(problems, [])
        self.assertEqual(info["warnings"], [])
        self.assertEqual(info["heartbeat"]["enabled"], True)

    def test_invalid_heartbeat_fields_are_reported(self):
        cases = (
            ({"enabled": False}, "enabled"),
            ({"enabled": "maybe"}, "enabled"),
            ({"enabled": " true "}, "enabled"),
            ({"enabled": True, "every": "1d"}, "every"),
            ({"enabled": True, "every": "0 9 * * mon,wed"}, "every"),
            ({"enabled": True, "target": 7}, "target"),
            ({"enabled": True, "timeoutSeconds": 0}, "timeoutSeconds"),
            ({"enabled": True, "timeoutSeconds": 3601}, "timeoutSeconds"),
            ({"enabled": True, "timeoutSeconds": "abc"}, "timeoutSeconds"),
            ({"enabled": True, "timeoutSeconds": "1e2"}, "timeoutSeconds"),
            ({"enabled": True, "timeoutSeconds": False}, "timeoutSeconds"),
            ({"enabled": True, "activeHours": "08:00-22:00"}, "activeHours"),
            ({"enabled": True, "activeHours": {"start": 8}}, "activeHours"),
        )
        for heartbeat, field in cases:
            self.set_heartbeat(heartbeat)
            problems, _info = self.mod.check_heartbeat(str(self.root), "default")
            self.assertTrue(any(field in p for p in problems), (heartbeat, problems))

    def test_values_qwenpaw_coerces_or_accepts_are_valid(self):
        for heartbeat in (
            {"enabled": True, "target": "inbox", "timeoutSeconds": 3600,
             "activeHours": {"start": "08:00", "end": "22:00"}},
            {"enabled": "true", "timeoutSeconds": "300",
             "activeHours": {"start": "8:00", "end": "22:00:00"}},
            {"enabled": True, "timeoutSeconds": "300.0"},
            {"enabled": 1, "target": "last", "timeoutSeconds": 300.0},
            {"enabled": True, "every": "0 9 * * mon-fri"},
        ):
            self.set_heartbeat(heartbeat)
            problems, info = self.mod.check_heartbeat(str(self.root), "default")
            self.assertEqual(problems, [], heartbeat)
            self.assertEqual(info["warnings"], [], heartbeat)

    def test_upstream_fallbacks_are_warnings_not_failures(self):
        self.set_heartbeat({"enabled": True, "target": "mail"})
        problems, info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertEqual(problems, [])
        self.assertTrue(any("target" in w for w in info["warnings"]), info["warnings"])
        self.set_heartbeat({"enabled": True, "activeHours": {"start": "24:00"}})
        problems, info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertEqual(problems, [])
        self.assertTrue(any("activeHours.start" in w for w in info["warnings"]), info["warnings"])

    def test_workspace_file_and_agent_json_problems_are_reported(self):
        (self.workspace / "HEARTBEAT.md").unlink()
        _write(self.root / "HEARTBEAT.md", "- check mail\n")
        problems, _info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertTrue(any("workspaces" in p for p in problems), problems)
        _write(self.workspace / "HEARTBEAT.md", "  \n")
        problems, _info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertTrue(any("empty" in p for p in problems), problems)
        (self.workspace / "agent.json").unlink()
        problems, _info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertTrue(any("agent.json" in p for p in problems), problems)
        _write(self.workspace / "agent.json", json.dumps({"name": "Default"}))
        problems, _info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertTrue(any("no heartbeat" in p for p in problems), problems)

    def test_env_override_legacy_note_and_invalid_json(self):
        (self.workspace / "HEARTBEAT.md").rename(self.workspace / "CHECK.md")
        env = {"QWENPAW_HEARTBEAT_FILE": "CHECK.md"}
        problems, info = self.mod.check_heartbeat(str(self.root), "default", env)
        self.assertEqual(problems, [])
        self.assertTrue(info["heartbeat_file"].endswith("CHECK.md"))
        _write(
            self.root / "config.json",
            json.dumps({"agents": {"defaults": {"heartbeat": {"enabled": True}}}}),
        )
        problems, info = self.mod.check_heartbeat(str(self.root), "default", env)
        self.assertEqual(problems, [])
        self.assertTrue(info.get("legacy_heartbeat"))
        _write(self.workspace / "agent.json", "{not json")
        problems, _info = self.mod.check_heartbeat(str(self.root), "default", env)
        self.assertTrue(any("cannot read" in p for p in problems), problems)

    def test_null_agent_json_non_object_agents_and_named_dow(self):
        _write(self.workspace / "agent.json", "null")
        problems, _info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertTrue(any("must contain a JSON object" in p for p in problems), problems)
        self.set_heartbeat({"enabled": True, "every": "1h"})
        for agents in ([], None, "bad"):
            _write(self.root / "config.json", json.dumps({"agents": agents}))
            problems, _info = self.mod.check_heartbeat(str(self.root), "default")
            self.assertEqual(problems, [])
        self.assertEqual(self.mod._parse_every("0 9 * * mon-fri"), (None, None))
        self.assertIsNotNone(self.mod._parse_every("0 9 * * mon,wed")[1])
        self.assertIsNotNone(self.mod._parse_every("0 9 * * mon,")[1])

    def test_cli_exit_codes_and_read_only(self):
        before = sorted(p.name for p in self.workspace.iterdir())
        ok = subprocess.run(
            [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("Heartbeat is enabled", ok.stdout)
        self.set_heartbeat({"enabled": True, "target": "mail"})
        warn = subprocess.run(
            [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(warn.returncode, 0, warn.stdout + warn.stderr)
        self.assertIn("Warnings:", warn.stdout)
        self.set_heartbeat({"enabled": False})
        bad = subprocess.run(
            [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        self.assertIn("Heartbeat will NOT run", bad.stdout)
        self.assertIn("enabled", bad.stdout)
        self.assertEqual(before, sorted(p.name for p in self.workspace.iterdir()))


if __name__ == "__main__":
    unittest.main()
