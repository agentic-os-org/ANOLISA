#!/usr/bin/env python3
"""Regression tests for session log record parsing and report ordering."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterable, Iterator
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
    spec = importlib.util.spec_from_file_location("skill_usage_session_hardening", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module()


def _command_event(command: str, timestamp=TS) -> str:
    return json.dumps(
        {
            "timestamp": timestamp,
            "message": {
                "content": [{"type": "toolCall", "arguments": {"command": command}}]
            },
        },
        ensure_ascii=False,
    )


def _read_event(arguments: dict, timestamp=TS) -> str:
    return json.dumps(
        {
            "timestamp": timestamp,
            "message": {
                "content": [
                    {"type": "toolCall", "name": "read", "arguments": arguments}
                ]
            },
        },
        ensure_ascii=False,
    )


class SessionLogHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs_dir = Path(self.tmp.name)
        self.sessions_dir = self.logs_dir / "agents" / "agent-1" / "sessions"
        self.sessions_dir.mkdir(parents=True)
        self.log = self.sessions_dir / "s1.jsonl"

    def test_malformed_timestamp_keeps_established_session_date(self) -> None:
        midnight_ms = 1767225600000  # 2026-01-01T00:00:00Z
        nan_event = (
            '{"timestamp": NaN, "message": {"content": '
            '[{"type": "toolCall", "arguments": {"command": "cat /skills/web/SKILL.md"}}]}}'
        )
        lines = [
            _command_event("cat /skills/web/SKILL.md", midnight_ms),
            _command_event("cat /skills/web/SKILL.md", "not-a-timestamp"),
            _command_event("cat /skills/web/SKILL.md", {"nested": 1}),
            _command_event("cat /skills/web/SKILL.md", 10**20),
            nan_event,
            _command_event("cat /skills/web/SKILL.md", None),
        ]
        self.log.write_text("\n".join(lines) + "\n", encoding="utf-8")

        _, by_skill, by_date = MOD.analyze_session_file(self.log)
        self.assertEqual(by_skill, {"web": 6})
        self.assertEqual(by_date, {"2026-01-01": {"web": 6}})

    def test_invalid_only_timestamp_stays_unknown(self) -> None:
        self.log.write_text(
            _command_event("cat /skills/web/SKILL.md", "not-a-timestamp") + "\n",
            encoding="utf-8",
        )
        _, by_skill, by_date = MOD.analyze_session_file(self.log)
        self.assertEqual(by_skill, {"web": 1})
        self.assertEqual(by_date, {"unknown": {"web": 1}})

    def test_read_uses_file_path_when_path_is_missing_null_or_blank(self) -> None:
        events = [
            _read_event({"file_path": "/ws/skills/alpha/SKILL.md"}),
            _read_event({"path": None, "file_path": "/ws/skills/beta/SKILL.md"}),
            _read_event({"path": "", "file_path": "/ws/skills/gamma/SKILL.md"}),
            _read_event({"path": "   ", "file_path": "/ws/skills/delta/SKILL.md"}),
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
        self.log.write_text("\n".join(events) + "\n", encoding="utf-8")

        _, by_skill, _ = MOD.analyze_session_file(self.log)
        self.assertEqual(
            by_skill, {"alpha": 1, "beta": 1, "gamma": 1, "delta": 1, "primary": 1}
        )

    def test_workspace_header_handles_leading_blanks_blank_cwd_and_non_dict(
        self,
    ) -> None:
        self.log.write_text(
            "\n   \n" + json.dumps({"cwd": "/ws/from-line-3"}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(MOD.get_workspace_from_session(self.log), "/ws/from-line-3")

        self.log.write_text(
            json.dumps({"cwd": "   "})
            + "\n"
            + _command_event("cat /skills/web/SKILL.md")
            + "\n",
            encoding="utf-8",
        )
        self.assertIsNone(MOD.get_workspace_from_session(self.log))
        workspace, by_skill, _ = MOD.analyze_session_file(
            self.log, configured_workspace="/ws/configured"
        )
        self.assertEqual(workspace, "/ws/configured")
        self.assertEqual(by_skill, {"web": 1})

        self.log.write_text(
            "\n[1, 2, 3]\n" + json.dumps({"cwd": "/ws/later"}) + "\n",
            encoding="utf-8",
        )
        self.assertIsNone(MOD.get_workspace_from_session(self.log))

        self.log.write_text("\n   \n\t\n", encoding="utf-8")
        self.assertIsNone(MOD.get_workspace_from_session(self.log))

    def test_config_workspaces_validates_container_shapes_and_entries(self) -> None:
        config = self.logs_dir / "openclaw.json"
        for payload, warning in (
            ("[]", "non-object config"),
            ('{"agents": null}', "invalid agents section"),
            ('{"agents": {"list": null}}', "invalid agents.list"),
            ('{"agents": {"list": "not-a-list"}}', "invalid agents.list"),
        ):
            with self.subTest(payload=payload):
                config.write_text(payload, encoding="utf-8")
                stdout = io.StringIO()
                with mock.patch("sys.stdout", stdout):
                    result = MOD.load_config_workspaces(config)
                self.assertEqual(result, {})
                self.assertIn(warning, stdout.getvalue())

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

    def test_reversed_discovery_keeps_workspace_and_session_order(self) -> None:
        other = self.logs_dir / "agents" / "Agent-2" / "sessions"
        other.mkdir(parents=True)
        configured = {"id": "Agent-2", "workspace": "/ws/configured"}
        (self.logs_dir / "openclaw.json").write_text(
            json.dumps({"agents": {"list": [configured]}}), encoding="utf-8"
        )
        call = _read_event({"path": "skills/web/SKILL.md"})
        for sessions, name, header in (
            (self.sessions_dir, "0.jsonl", {}),
            (self.sessions_dir, "B.jsonl", {"cwd": "/ws/b"}),
            (self.sessions_dir, "a.jsonl", {"cwd": "/ws/a"}),
            (other, "x.jsonl", {"cwd": "/ws/x"}),
        ):
            (sessions / name).write_text(
                f"{json.dumps(header)}\n{call}\n", encoding="utf-8"
            )

        # Mixed case distinguishes literal names from platform-specific Path order.
        def descending(paths: Iterable[Path]) -> Iterator[Path]:
            return iter(sorted(paths, key=lambda path: path.name, reverse=True))

        iterdir, glob = Path.iterdir, Path.glob
        with (
            mock.patch.object(Path, "iterdir", lambda p: descending(iterdir(p))),
            mock.patch.object(Path, "glob", lambda p, pat: descending(glob(p, pat))),
        ):
            report = MOD.analyze_all_sessions(self.logs_dir)

        self.assertEqual(
            report["workspaces"], {"Agent-2": "/ws/configured", "agent-1": "/ws/b"}
        )
        self.assertEqual(
            [(s["agent"], s["session"], s["workspace"]) for s in report["by_session"]],
            [
                ("Agent-2", "x.jsonl", "/ws/x"),
                ("agent-1", "0.jsonl", "unknown"),
                ("agent-1", "B.jsonl", "/ws/b"),
                ("agent-1", "a.jsonl", "/ws/a"),
            ],
        )
        self.assertEqual(
            report["by_agent"], {"Agent-2": {"web": 1}, "agent-1": {"web": 3}}
        )

    def test_print_report_ties_are_deterministic(self) -> None:
        for name in ("b.jsonl", "a.jsonl"):
            (self.sessions_dir / name).write_text(
                "\n".join(
                    [
                        _command_event("cat /skills/zulu/SKILL.md"),
                        _command_event("cat /skills/alpha/SKILL.md"),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--logs-dir",
                str(self.logs_dir),
                "--mode",
                "all",
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        in_proc = MOD.analyze_all_sessions(self.logs_dir)
        stdout = io.StringIO()
        with mock.patch("sys.stdout", stdout):
            MOD.print_report(in_proc, "all")

        for label, out in (("cli", proc.stdout), ("in-process", stdout.getvalue())):
            with self.subTest(source=label):
                by_agent = out.split("By agent:")[1].split("By date:")[0]
                self.assertLess(by_agent.index("alpha: 2"), by_agent.index("zulu: 2"))

                by_date = out.split("By date:")[1].split("By session:")[0]
                self.assertLess(by_date.index("alpha: 2"), by_date.index("zulu: 2"))

                by_session = out.split("By session:")[1]
                self.assertLess(
                    by_session.index("agent-1/a.jsonl"),
                    by_session.index("agent-1/b.jsonl"),
                )
                first_block = by_session.split("agent-1/b.jsonl")[0]
                self.assertLess(
                    first_block.index("alpha: 1"), first_block.index("zulu: 1")
                )


if __name__ == "__main__":
    unittest.main()
