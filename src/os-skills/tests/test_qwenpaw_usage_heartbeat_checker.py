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

    def run_workspace_cli(self, *args, working_dir="", home=None):
        home = str(self.root) if home is None else home
        env = dict(os.environ, HOME=home, USERPROFILE=home, QWENPAW_WORKING_DIR=working_dir)
        env.pop("QWENPAW_HEARTBEAT_FILE", None)
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], cwd=self.root, env=env,
            capture_output=True, text=True, timeout=10,
        )

    def test_profile_uses_both_files_from_the_configured_workspace(self):
        custom = self.root / "custom ops"
        _write(custom / "HEARTBEAT.md", "check status\n")
        _write(custom / "agent.json", json.dumps({"heartbeat": {"enabled": False}}))
        for path in (str(custom), "~/custom ops"):
            with self.subTest(path=path):
                profiles = {"default": {"workspace_dir": path}}
                _write(self.root / "config.json", json.dumps({"agents": {"profiles": profiles}}))
                result = self.run_workspace_cli("--working-dir", str(self.root))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(str(custom), result.stdout)
                self.assertIn("enabled", result.stdout)

        _write(custom / "agent.json", json.dumps({"heartbeat": {"enabled": True, "every": "1h"}}))
        (self.workspace / "HEARTBEAT.md").unlink()
        result = self.run_workspace_cli("--working-dir", str(self.root))
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn(str(custom / "HEARTBEAT.md"), result.stdout)

    def test_unregistered_agent_does_not_use_a_stale_workspace(self):
        profiles = {"other": {"workspace_dir": str(self.workspace)}}
        _write(self.root / "config.json", json.dumps({"agents": {"profiles": profiles}}))
        problems, info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertTrue(problems)
        self.assertIsNone(info["workspace"])

    def test_bad_profile_path_does_not_use_a_stale_workspace(self):
        for value in ("", None, 1, "invalid\x00path"):
            with self.subTest(value=value):
                profiles = {"default": {"workspace_dir": value}}
                _write(self.root / "config.json", json.dumps({"agents": {"profiles": profiles}}))
                problems, info = self.mod.check_heartbeat(str(self.root), "default")
                self.assertTrue(problems)
                self.assertIsNone(info["workspace"])

    def test_profile_tilde_workspace_requires_usable_home(self):
        profiles = {"default": {"workspace_dir": "~/ws"}}
        _write(self.root / "config.json", json.dumps({"agents": {"profiles": profiles}}))
        for home in ("", "   ", "relative-home", "bad\nhome"):
            with self.subTest(home=home):
                result = self.run_workspace_cli("--working-dir", str(self.root), home=home)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(
                    "cannot expand home directory in workspace_dir for agent 'default'",
                    result.stdout,
                )
                self.assertIn("home directory is unavailable or blank", result.stdout)
                self.assertIn("Workspace: None", result.stdout)
                self.assertNotIn("/ws/HEARTBEAT.md", result.stdout)
                self.assertNotIn("relative-home/ws", result.stdout)

    def test_profile_workspace_dir_rejects_control_characters(self):
        for value in ("bad\npath", "bad\rpath", "bad\x1bpath", "bad\x7fpath"):
            with self.subTest(value=value):
                profiles = {"default": {"workspace_dir": value}}
                _write(self.root / "config.json", json.dumps({"agents": {"profiles": profiles}}))
                problems, info = self.mod.check_heartbeat(str(self.root), "default")
                self.assertTrue(problems)
                self.assertIsNone(info["workspace"])
                result = self.run_workspace_cli("--working-dir", str(self.root))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("Workspace: None", result.stdout)
                self.assertNotIn("path/HEARTBEAT.md", result.stdout)

    def test_profile_unknown_tilde_user_is_rejected(self):
        if os.name == "nt":
            self.skipTest("~user expansion is POSIX-only")
        profiles = {"default": {"workspace_dir": "~no_such_user_zz/ws"}}
        _write(self.root / "config.json", json.dumps({"agents": {"profiles": profiles}}))
        problems, info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertTrue(problems)
        self.assertIsNone(info["workspace"])
        self.assertIn("cannot expand home directory", " ".join(problems))

    def test_default_working_dir_requires_usable_home(self):
        default = self.root / ".qwenpaw/workspaces/default"
        _write(default / "HEARTBEAT.md", "- check mail\n")
        _write(default / "agent.json", json.dumps({"heartbeat": {"enabled": True, "every": "1h"}}))
        self.assertEqual(self.run_workspace_cli().returncode, 0)
        for home in ("", "relative-home", "bad\nhome"):
            with self.subTest(home=home):
                result = self.run_workspace_cli(home=home)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(
                    "cannot expand home directory in default working directory",
                    result.stdout,
                )
                self.assertIn("Workspace: None", result.stdout)
                self.assertNotIn("/.qwenpaw", result.stdout)

    def test_working_dir_expansion_rejects_blank_or_relative_home(self):
        for value in ("~/missing", "~/runtime dir"):
            for home in ("", "relative-home"):
                with self.subTest(value=value, home=home):
                    result = self.run_workspace_cli("--working-dir", value, home=home)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn(
                        "cannot expand home directory in working directory",
                        result.stdout,
                    )
                    self.assertIn("Workspace: None", result.stdout)
                    self.assertNotIn("/missing", result.stdout)
                    self.assertNotIn("relative-home/", result.stdout)
        result = self.run_workspace_cli(working_dir="~/rt", home="")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("cannot expand home directory in QWENPAW_WORKING_DIR", result.stdout)
        self.assertIn("Workspace: None", result.stdout)
        self.assertNotIn("/rt/", result.stdout)

    def test_working_dir_expands_tilde_with_absolute_home_and_rejects_blank_option(self):
        runtime = self.root / "runtime dir"
        workspace = runtime / "workspaces/default"
        _write(workspace / "HEARTBEAT.md", "- check mail\n")
        _write(workspace / "agent.json", json.dumps({"heartbeat": {"enabled": True, "every": "1h"}}))
        result = self.run_workspace_cli("--working-dir", "~/runtime dir")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Workspace: {workspace.resolve()}", result.stdout)
        blank = self.run_workspace_cli("--working-dir", "")
        self.assertEqual(blank.returncode, 1, blank.stdout)
        self.assertIn("working directory must be a non-empty path", blank.stdout)
        self.assertIn("Workspace: None", blank.stdout)

    def test_cli_prefers_explicit_root_then_environment_then_legacy(self):
        default = self.root / ".qwenpaw/workspaces/default"
        legacy = self.root / ".copaw/workspaces/default"
        custom = self.root / "runtime dir/workspaces/default"
        for workspace in (default, legacy, custom):
            _write(workspace / "HEARTBEAT.md", "- check mail\n")
            _write(workspace / "agent.json", json.dumps({"heartbeat": {"enabled": workspace == default}}))
        cases = [
            ([], "", legacy, 1),
            ([], "~/runtime dir", custom, 1),
            (["--working-dir", str(self.root / ".qwenpaw")], str(custom.parents[1]), default, 0),
        ]
        for args, value, selected, status in cases:
            with self.subTest(args=args, env=value):
                result = self.run_workspace_cli(*args, working_dir=value)
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertIn(f"Workspace: {selected.resolve()}", result.stdout)
                if status:
                    self.assertIn("heartbeat.enabled", result.stdout)

    def test_cli_preserves_status_with_non_ascii_paths_on_ascii_stdout(self) -> None:
        name = "心跳.md"
        _write(self.workspace / name, "- check mail\n")
        env = dict(
            os.environ, PYTHONIOENCODING="ascii:strict", QWENPAW_HEARTBEAT_FILE=name
        )
        for enabled, status, message in (
            (True, 0, "Heartbeat is enabled"),
            (False, 1, "heartbeat.enabled"),
        ):
            with self.subTest(enabled=enabled):
                self.set_heartbeat({"enabled": enabled, "every": "1h"})
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
                    env=env, capture_output=True, encoding="ascii", timeout=10,
                )
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertIn(r"\u5fc3\u8df3.md", result.stdout)
                self.assertIn(message, result.stdout)

    def test_cli_does_not_fall_back_from_missing_runtime_directory(self):
        default = self.root / ".qwenpaw/workspaces/default"
        _write(default / "HEARTBEAT.md", "- check mail\n")
        _write(default / "agent.json", '{"heartbeat":{"enabled":true}}')
        self.assertEqual(self.run_workspace_cli().returncode, 0)
        missing = self.root / "missing"
        result = self.run_workspace_cli(working_dir=str(missing))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(str(missing.resolve()), result.stdout)
        self.assertFalse(missing.exists())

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

    def test_parse_every_rejects_out_of_range_cron_fields(self):
        for value, field in (
            ("60 9 * * *", "minute"),
            ("0 25 * * *", "hour"),
            ("0 0 0 * *", "day"),
            ("0 0 32 * *", "day"),
            ("0 0 * 13 *", "month"),
            ("0 0 * 0 *", "month"),
            ("0 9 * * 8", "day-of-week"),
            ("0 9 * * 1-8", "day-of-week"),
            ("0 9 * * 6-1", "day-of-week"),
            ("*/0 * * * *", "minute"),
            ("0 9 1-31 * *", None),
            ("0 9 * 1-12 *", None),
            ("0 9 * * 1-7", None),
            ("0 0 1 1 *", None),
            ("59 23 31 12 *", None),
            ("0 9 * * 0", None),
            ("0 9 * * sun", None),
            ("0 9 * * mon-sun", None),
            ("*/15 0-23 1-31 1-12 *", None),
        ):
            seconds, error = self.mod._parse_every(value)
            self.assertIsNone(seconds, value)
            if field is None:
                self.assertIsNone(error, value)
            else:
                self.assertIn(field, error or "", value)

    def test_cron_sunday_aliases_follow_qwenpaw_weekday_order(self) -> None:
        # QwenPaw turns 6-0 into sat-sun and 0-6 into sun-sat before scheduling.
        for field in ("7", "6-0", "6-7", "0-7", "0,3,7", "1-5,6-0", "5-0/2", "sat-sun"):
            with self.subTest(field=field):
                self.assertEqual(
                    self.mod._parse_every(f"0 9 * * {field}"), (None, None)
                )
        for field in ("0-6", "7-2", "0-1,3", "2,0-6/2", "5-0/3", "*/7", "07"):
            with self.subTest(field=field):
                self.assertIn(
                    "day-of-week", self.mod._parse_every(f"0 9 * * {field}")[1] or ""
                )

    def test_single_weekday_with_step_matches_named_weekday(self) -> None:
        # QwenPaw turns a single numeric weekday into a name (6 -> sat), and
        # APScheduler accepts named weekdays with any positive step suffix.
        for field in ("6/2", "5/2", "4/3", "3/4", "2/5", "1/6", "0/7", "7/7",
                      "7/2", "1,6/2", "6/2,0"):
            with self.subTest(field=field):
                self.assertEqual(
                    self.mod._parse_every(f"0 9 * * {field}"), (None, None)
                )
        for field in ("6/0", "0/0", "7/0", "6/", "1/", "6/2,0-6"):
            with self.subTest(field=field):
                self.assertIn(
                    "day-of-week", self.mod._parse_every(f"0 9 * * {field}")[1] or ""
                )

    def test_cli_accepts_single_weekday_with_step(self) -> None:
        self.set_heartbeat({"enabled": True, "every": "0 9 * * 6/2"})
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Heartbeat is enabled", proc.stdout)
        self.set_heartbeat({"enabled": True, "every": "0 9 * * 6/0"})
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("day-of-week", proc.stdout)

    def test_cli_checks_sunday_ranges_without_rewriting_config(self) -> None:
        config = self.workspace / "agent.json"
        for field, status in (("0-6", 1), ("6-0", 0), ("7", 0)):
            with self.subTest(field=field):
                self.set_heartbeat({"enabled": True, "every": f"0 9 * * {field}"})
                original = config.read_bytes()
                proc = subprocess.run(
                    [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
                self.assertEqual(config.read_bytes(), original)
                if status:
                    self.assertIn("day-of-week", proc.stdout)
                    self.assertIn(field, proc.stdout)

    def test_numeric_cron_steps_use_each_expression_span(self) -> None:
        for spec, field in (
            ("*/60 * * * *", "minute"),
            ("0,5-9/5 * * * *", "minute"),
            ("0 20/4 * * *", "hour"),
            ("0 0 */31 * *", "day"),
            ("0 0 * 1-12/12 *", "month"),
            ("0 0 * * 2-5/4", "day-of-week"),
            ("*/ * * * *", "minute"),
            ("0 0 * * 1/", "day-of-week"),
            ("0 0 * * mon/0", "day-of-week"),
        ):
            with self.subTest(spec=spec):
                self.assertIn(field, self.mod._parse_every(spec)[1] or "")
        for spec in (
            "*/59 20/3 */30 1-12/11 2-5/3",
            "0,5-9/4 * * * *",
            "0 0 * * mon/2",
            "0 0 * * mon-fri/6",
        ):
            self.assertEqual(self.mod._parse_every(spec), (None, None), spec)

    def test_every_needs_one_possible_calendar_date(self) -> None:
        for fields in ("30 2", "30-31 2", "31 4,6,9,11", "31 4-6/2", "31 9/2"):
            with self.subTest(fields=fields):
                error = self.mod._parse_every(f"0 9 {fields} *")[1]
                self.assertIn("day", error or "")
                self.assertIn("month", error or "")
        for fields in ("29 2", "28,31 2", "30 2,3", "31 4-6", "31 6/3", "31 */2", "* 2"):
            with self.subTest(fields=fields):
                self.assertEqual(self.mod._parse_every(f"0 9 {fields} *"), (None, None))

    def test_cli_rejects_an_impossible_date_without_changing_config(self) -> None:
        self.set_heartbeat({"enabled": True, "every": "0 9 31 4 *"})
        config = self.workspace / "agent.json"
        original = config.read_bytes()
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
            check=False, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("heartbeat.every", result.stdout)
        self.assertIn("month", result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertEqual(config.read_bytes(), original)

    def test_cli_reports_bad_cron_steps_without_tracebacks(self) -> None:
        huge = "9" * 5000
        for minute in ("*/60", huge, f"1-{huge}/2", f"*/{huge}"):
            with self.subTest(minute=minute[:12]):
                self.set_heartbeat({"enabled": True, "every": f"{minute} * * * *"})
                proc = subprocess.run(
                    [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
                    capture_output=True, text=True, encoding="utf-8",
                )
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stderr, "")
                self.assertIn("heartbeat.every", proc.stdout)
                self.assertIn("minute", proc.stdout)

    def test_out_of_range_cron_field_fails_the_check(self):
        for value, field in (("0 25 * * *", "hour"), ("60 9 * * *", "minute"),
                             ("0 0 0 * *", "day"), ("0 0 * 13 *", "month")):
            with self.subTest(value=value):
                self.set_heartbeat({"enabled": True, "every": value})
                problems, _info = self.mod.check_heartbeat(str(self.root), "default")
                self.assertTrue(
                    any("heartbeat.every" in p and field in p for p in problems), problems
                )

    def test_cli_reports_out_of_range_cron_field(self):
        self.set_heartbeat({"enabled": True, "every": "0 25 * * *"})
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("Heartbeat will NOT run", proc.stdout)
        self.assertIn("hour", proc.stdout)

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

    def test_cli_checks_heartbeat_model_field_names(self):
        # HeartbeatConfig.model_dump() uses Python names unless by_alias is set.
        for field, value in (
            ("timeout_seconds", 0),
            ("timeout_seconds", 3601),
            ("active_hours", []),
            ("active_hours", {"start": 8}),
        ):
            with self.subTest(field=field, value=value):
                self.set_heartbeat({"enabled": True, field: value})
                result = self.run_workspace_cli("--working-dir", str(self.root))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("heartbeat." + field, result.stdout)

    def test_cli_rejects_non_ascii_timeout_digits(self) -> None:
        config = self.workspace / "agent.json"
        for field, value in (
            ("timeoutSeconds", "３００"),
            ("timeout_seconds", "٣٠٠"),
            ("timeoutSeconds", "3０0.0"),
        ):
            with self.subTest(field=field, value=value):
                self.set_heartbeat({"enabled": True, field: value})
                original = config.read_bytes()
                result = self.run_workspace_cli("--working-dir", str(self.root))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("heartbeat." + field, result.stdout)
                self.assertEqual(result.stderr, "")
                self.assertEqual(config.read_bytes(), original)

    def test_timeout_digit_rule_does_not_apply_to_schedules(self) -> None:
        for every, timeout in (("١h", " +3_00.0 "), ("0 ٩ * * *", "\u3000300\u3000")):
            with self.subTest(every=every):
                self.set_heartbeat({
                    "enabled": True, "every": every,
                    "timeoutSeconds": timeout, "timeout_seconds": "３００",
                })
                problems, _ = self.mod.check_heartbeat(str(self.root), "default")
                self.assertEqual(problems, [])

    def test_model_names_keep_coercion_and_active_window_warnings(self):
        self.set_heartbeat({
            "enabled": True, "timeout_seconds": "300.0", "active_hours": {"end": "25:00"},
        })
        problems, info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertEqual(problems, [])
        self.assertTrue(any("active_hours.end" in w for w in info["warnings"]), info)

    def test_explicit_heartbeat_aliases_win_even_when_null(self):
        self.set_heartbeat({
            "enabled": True, "timeoutSeconds": 300, "timeout_seconds": 0,
            "activeHours": None, "active_hours": {"start": 8},
        })
        problems, info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertEqual(problems, [])
        self.assertEqual(info["warnings"], [])
        self.set_heartbeat({"enabled": True, "timeoutSeconds": None, "timeout_seconds": 300})
        problems, _ = self.mod.check_heartbeat(str(self.root), "default")
        self.assertTrue(any("heartbeat.timeoutSeconds" in p for p in problems), problems)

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

    def test_rejects_agent_id_path_traversal(self):
        escaped = self.root / "escaped"
        _write(escaped / "HEARTBEAT.md", "- check mail\n")
        _write(escaped / "agent.json", json.dumps({"heartbeat": {"enabled": True}}))
        for agent_id in ("../escaped", "..\\escaped", "a/b", "a\\b", ".", "..", "", "/tmp"):
            with self.subTest(agent_id=agent_id):
                problems, info = self.mod.check_heartbeat(str(self.root), agent_id)
                self.assertTrue(any("--agent-id" in p for p in problems), problems)
                self.assertIsNone(info["workspace"])
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "--working-dir", str(self.root), "--agent-id", agent_id],
                    capture_output=True, text=True, encoding="utf-8",
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("--agent-id", result.stdout)
                self.assertNotIn("Heartbeat is enabled", result.stdout)

    def test_rejects_heartbeat_filename_path_separators(self):
        for filename in ("../HEARTBEAT.md", "sub/HEARTBEAT.md", "sub\\HEARTBEAT.md", ".", "..", "", "/tmp/HEARTBEAT.md"):
            with self.subTest(filename=filename):
                env = {"QWENPAW_HEARTBEAT_FILE": filename}
                problems, info = self.mod.check_heartbeat(str(self.root), "default", env)
                self.assertTrue(any("QWENPAW_HEARTBEAT_FILE" in p for p in problems), problems)
                self.assertIsNone(info["heartbeat_file"])
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
                    capture_output=True, text=True, encoding="utf-8",
                    env={**os.environ, **env},
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("QWENPAW_HEARTBEAT_FILE", result.stdout)
                self.assertNotIn("Heartbeat is enabled", result.stdout)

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

    def test_malformed_or_overflowing_numeric_values_report_problems(self):
        import os

        huge = "9" * 5000
        for bad_timeout in ("_1.0", "1_.0", "1__0.0", "_.0", "+_1.0", f"{huge}.0"):
            self.set_heartbeat({"enabled": True, "timeoutSeconds": bad_timeout})
            res = subprocess.run(
                [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(res.returncode, 1, bad_timeout)
            self.assertEqual(res.stderr, "", bad_timeout)
            self.assertIn("timeoutSeconds", res.stdout)

        for bad_every in ("999999999999s", "99999999999999s", f"{huge}s"):
            self.set_heartbeat({"enabled": True, "every": bad_every})
            for extra_env in ({}, {"PYTHONINTMAXSTRDIGITS": "0"}):
                res = subprocess.run(
                    [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    env={**os.environ, **extra_env},
                )
                self.assertEqual(res.returncode, 1, (bad_every, extra_env))
                self.assertEqual(res.stderr, "", (bad_every, extra_env))
                self.assertIn("heartbeat.every", res.stdout)

        self.set_heartbeat(
            {"enabled": True, "activeHours": {"start": "999999999999:00", "end": "22:00"}}
        )
        problems, _info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertTrue(any("activeHours.start" in p for p in problems), problems)

    def test_utf8_bom_fallback_encodings_and_deep_json(self):
        hb_path = self.workspace / "HEARTBEAT.md"
        agent_path = self.workspace / "agent.json"
        legacy_path = self.root / "config.json"

        # Empty BOM-only HEARTBEAT.md fails as empty rather than falsely passing.
        hb_path.write_bytes(b"\xef\xbb\xbf   \n")
        problems, _info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertTrue(any("empty" in p for p in problems), problems)

        # Valid BOM-prefixed HEARTBEAT.md, agent.json, and config.json all succeed.
        hb_path.write_bytes(b"\xef\xbb\xbf- check inbox\n")
        agent_path.write_bytes(
            b"\xef\xbb\xbf" + json.dumps({"heartbeat": {"enabled": True}}).encode("utf-8")
        )
        legacy_path.write_bytes(
            b"\xef\xbb\xbf"
            + json.dumps(
                {"agents": {"defaults": {"heartbeat": {"enabled": True}}}}
            ).encode("utf-8")
        )
        problems, info = self.mod.check_heartbeat(str(self.root), "default")
        self.assertEqual(problems, [])
        self.assertTrue(info.get("legacy_heartbeat"))

        # QwenPaw encoding fallback accepts GBK and CP1252/Latin-1 HEARTBEAT.md files.
        for payload in ("- 检查邮件\n".encode("gbk"), b"\x93check inbox\x94\n"):
            hb_path.write_bytes(payload)
            problems, _info = self.mod.check_heartbeat(str(self.root), "default")
            self.assertEqual(problems, [], payload)

        # Deeply nested BOM-prefixed optional config.json exits 0 without RecursionError.
        deep_array = b"\xef\xbb\xbf" + (b"[" * 1500) + (b"]" * 1500)
        legacy_path.write_bytes(deep_array)
        res = subprocess.run(
            [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(res.stderr, "")

        # Invalid UTF-8 or deeply nested agent.json exits 1 without a traceback.
        for bad_agent in (b"\xff\xfe\xfa\xfb", deep_array):
            agent_path.write_bytes(bad_agent)
            res = subprocess.run(
                [sys.executable, str(SCRIPT), "--working-dir", str(self.root)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(res.returncode, 1)
            self.assertEqual(res.stderr, "")
            self.assertIn("Heartbeat will NOT run:", res.stdout)


if __name__ == "__main__":
    unittest.main()
