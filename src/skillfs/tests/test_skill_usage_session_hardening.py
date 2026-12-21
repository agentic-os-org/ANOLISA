#!/usr/bin/env python3
"""Hardening regression tests for skill_usage_from_session_logs.py."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "skills"
    / "skillfs-mount"
    / "scripts"
    / "skill_usage_from_session_logs.py"
)

TS = "2026-01-01T00:00:00Z"


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "skill_usage_session_hardening_mod", SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module()


def _tool_event(command: str, timestamp=TS) -> str:
    return json.dumps(
        {
            "timestamp": timestamp,
            "message": {
                "content": [{"type": "toolCall", "arguments": {"command": command}}]
            },
        },
        ensure_ascii=False,
    )


def _read_event(args: dict, timestamp=TS) -> str:
    return json.dumps(
        {
            "timestamp": timestamp,
            "message": {
                "content": [{"type": "toolCall", "name": "read", "arguments": args}]
            },
        },
        ensure_ascii=False,
    )


class SessionLogsHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs_dir = Path(self.tmp.name)
        self.sessions_dir = self.logs_dir / "agents" / "agent-1" / "sessions"
        self.sessions_dir.mkdir(parents=True)
        self.log = self.sessions_dir / "s1.jsonl"

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--logs-dir", str(self.logs_dir), *args],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    def test_malformed_timestamp_preserves_established_session_date(self) -> None:
        midnight = 1767225600000  # 2026-01-01T00:00:00Z
        nan_line = (
            '{"timestamp": NaN, "message": {"content": '
            '[{"type": "toolCall", "arguments": {"command": "cat /skills/web/SKILL.md"}}]}}'
        )
        self.log.write_text(
            "\n".join(
                [
                    _tool_event("cat /skills/web/SKILL.md", midnight),
                    _tool_event("cat /skills/web/SKILL.md", "not-a-timestamp"),
                    _tool_event("cat /skills/web/SKILL.md", {"nested": 1}),
                    _tool_event("cat /skills/web/SKILL.md", 10**20),
                    nan_line,
                    _tool_event("cat /skills/web/SKILL.md", None),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        _, by_skill, by_date = MOD.analyze_session_file(self.log)
        self.assertEqual(by_skill, {"web": 6})
        self.assertEqual(by_date, {"2026-01-01": {"web": 6}})

    def test_standalone_malformed_timestamp_remains_unknown(self) -> None:
        self.log.write_text(
            _tool_event("cat /skills/web/SKILL.md", "not-a-timestamp") + "\n",
            encoding="utf-8",
        )
        _, by_skill, by_date = MOD.analyze_session_file(self.log)
        self.assertEqual(by_skill, {"web": 1})
        self.assertEqual(by_date, {"unknown": {"web": 1}})

    def test_read_falls_back_to_file_path_when_path_is_none_empty_or_blank(
        self,
    ) -> None:
        self.log.write_text(
            "\n".join(
                [
                    _read_event(
                        {"path": None, "file_path": "/ws/skills/alpha/SKILL.md"}
                    ),
                    _read_event({"path": "", "file_path": "/ws/skills/beta/SKILL.md"}),
                    _read_event(
                        {"path": "   ", "file_path": "/ws/skills/gamma/SKILL.md"}
                    ),
                    _read_event(
                        {
                            "path": "/ws/skills/primary/SKILL.md",
                            "file_path": "/ws/skills/ignored/SKILL.md",
                        }
                    ),
                    _read_event(
                        {
                            "path": "/ws/docs/not-a-skill.md",
                            "file_path": "/ws/skills/should-not-override/SKILL.md",
                        }
                    ),
                    _read_event(
                        {
                            "path": 123,
                            "file_path": "/ws/skills/invalid-type/SKILL.md",
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        _, by_skill, _ = MOD.analyze_session_file(self.log)
        self.assertEqual(by_skill, {"alpha": 1, "beta": 1, "gamma": 1, "primary": 1})

    def test_workspace_header_handles_blank_lines_whitespace_cwd_and_non_dict(
        self,
    ) -> None:
        # 1. Leading blank lines before header
        self.log.write_text(
            "\n   \n" + json.dumps({"cwd": "/ws/from-line-3"}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(MOD.get_workspace_from_session(self.log), "/ws/from-line-3")

        # 2. Whitespace-only cwd must not override configured_workspace
        self.log.write_text(
            json.dumps({"cwd": "   "})
            + "\n"
            + _tool_event("cat /skills/web/SKILL.md")
            + "\n",
            encoding="utf-8",
        )
        self.assertIsNone(MOD.get_workspace_from_session(self.log))
        workspace, by_skill, _ = MOD.analyze_session_file(
            self.log, configured_workspace="/ws/configured"
        )
        self.assertEqual(workspace, "/ws/configured")
        self.assertEqual(by_skill, {"web": 1})

        # 3. Non-dict header record
        self.log.write_text(
            "\n[1, 2, 3]\n" + json.dumps({"cwd": "/ws/later"}) + "\n",
            encoding="utf-8",
        )
        self.assertIsNone(MOD.get_workspace_from_session(self.log))

        # 4. Whitespace-only file
        self.log.write_text("\n   \n\t\n", encoding="utf-8")
        self.assertIsNone(MOD.get_workspace_from_session(self.log))

    def test_config_workspaces_handles_malformed_shapes_and_mixed_entries(self) -> None:
        config = self.logs_dir / "openclaw.json"
        for payload, expected_warn in (
            ("[]", "non-object config"),
            ('{"agents": null}', "invalid agents section"),
            ('{"agents": {"list": null}}', "invalid agents.list"),
        ):
            with self.subTest(payload=payload):
                config.write_text(payload, encoding="utf-8")
                stdout = io.StringIO()
                with mock.patch("sys.stdout", stdout):
                    result = MOD.load_config_workspaces(config)
                self.assertEqual(result, {})
                self.assertIn(expected_warn, stdout.getvalue())

        # Mixed valid and invalid agent entries exercise the full agent_list loop
        mixed = {
            "agents": {
                "list": [
                    "not-a-dict",
                    {"id": 123, "workspace": "/ws/bad-id"},
                    {"id": "empty-ws", "workspace": ""},
                    {"id": "agent-ok", "workspace": "/ws/ok"},
                ]
            }
        }
        config.write_text(json.dumps(mixed), encoding="utf-8")
        self.assertEqual(MOD.load_config_workspaces(config), {"agent-ok": "/ws/ok"})

    def test_deterministic_tie_breaking_in_print_report(self) -> None:
        (self.sessions_dir / "b.jsonl").write_text(
            "\n".join(
                [
                    _tool_event("cat /skills/zulu/SKILL.md"),
                    _tool_event("cat /skills/alpha/SKILL.md"),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (self.sessions_dir / "a.jsonl").write_text(
            "\n".join(
                [
                    _tool_event("cat /skills/zulu/SKILL.md"),
                    _tool_event("cat /skills/alpha/SKILL.md"),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        proc = self.run_cli("--mode", "all")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        in_proc_results = MOD.analyze_all_sessions(self.logs_dir)
        in_proc_stdout = io.StringIO()
        with mock.patch("sys.stdout", in_proc_stdout):
            MOD.print_report(in_proc_results, "all")

        for label, out in (
            ("cli", proc.stdout),
            ("in-process", in_proc_stdout.getvalue()),
        ):
            with self.subTest(source=label):
                by_agent_section = out.split("By agent:")[1].split("By date:")[0]
                self.assertLess(
                    by_agent_section.index("alpha: 2"),
                    by_agent_section.index("zulu: 2"),
                )

                by_date_section = out.split("By date:")[1].split("By session:")[0]
                self.assertLess(
                    by_date_section.index("alpha: 2"),
                    by_date_section.index("zulu: 2"),
                )

                by_session_section = out.split("By session:")[1]
                self.assertLess(
                    by_session_section.index("agent-1/a.jsonl"),
                    by_session_section.index("agent-1/b.jsonl"),
                )
                first_session_block = by_session_section.split("agent-1/b.jsonl")[0]
                self.assertLess(
                    first_session_block.index("alpha: 1"),
                    first_session_block.index("zulu: 1"),
                )


if __name__ == "__main__":
    unittest.main()
