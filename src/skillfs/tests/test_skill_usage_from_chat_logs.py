#!/usr/bin/env python3
"""Regression tests for skill_usage_from_chat_logs.py.

Drives the real CLI over a temporary copilot-shell-format log tree. A log
that interleaves well-formed tool calls with malformed records must still
exit 0 and tally only the well-formed calls.

Empty functionCall records must remain skipped rather than counted as
unnamed tools.
"""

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
    / "skill_usage_from_chat_logs.py"
)

TS = "2026-01-01T00:00:00Z"


def event(parts):
    return json.dumps({"timestamp": TS, "message": {"parts": parts}}, ensure_ascii=False)


def skill_call(name):
    return {"functionCall": {"name": "skill", "args": {"skill": name}}}


class ChatLogsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs_dir = Path(self.tmp.name)
        chats = self.logs_dir / "projects" / "p1" / "chats"
        chats.mkdir(parents=True)
        self.log = chats / "s1.jsonl"

    def write_log(self, lines):
        self.log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--logs-dir", str(self.logs_dir), *args],
            capture_output=True,
            text=True,
            timeout=60,
        )


class TestChatReportEncoding(ChatLogsTestCase):
    @mock.patch.dict("os.environ", PYTHONIOENCODING="ascii:strict")
    def test_narrow_output_keeps_tool_and_skill_totals(self):
        self.write_log([event([
            {"functionCall": {"name": "查找"}},
            skill_call("部署"),
            skill_call("deploy"),
        ])])
        result = self.run_cli("--all-tools")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(r"\u67e5\u627e: 1", result.stdout)
        self.assertIn(r"\u90e8\u7f72: 1", result.stdout)
        self.assertIn("deploy: 1", result.stdout)
        self.assertIn("Total skill invocations: 2", result.stdout)

    @mock.patch.dict("os.environ", PYTHONIOENCODING="utf-8:strict")
    def test_utf8_keeps_readable_names_around_an_unpaired_surrogate(self):
        self.write_log([
            event([skill_call("bad")]).replace('"bad"', r'"bad\ud800"'),
            event([skill_call("部署")]),
        ])
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--logs-dir", str(self.logs_dir)],
            capture_output=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(r"bad\ud800: 1", result.stdout)
        self.assertIn("部署: 1", result.stdout)
        self.assertIn("Total skill invocations: 2", result.stdout)


class TestSkillArguments(ChatLogsTestCase):
    def test_invocations_are_distinct_from_list_requests(self):
        def call(**args):
            return {"functionCall": {"name": "skill", "args": args}}

        self.write_log([event([
            skill_call("legacy"),
            call(action="invoke", name="triage"),
            call(name="triage"),
            call(action="list", name="ignored", skill="ignored"),
            call(action="invoke", name=["bad"]),
            call(action="invoke", name="triage", skill="legacy"),
            {"functionCall": {"name": "read", "args": {"name": "ignored"}}},
        ])])
        proc = self.run_cli("--all-tools")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("7 tool calls total", proc.stdout)
        self.assertIn("skill: 6", proc.stdout)
        self.assertIn("legacy: 1", proc.stdout)
        self.assertIn("triage: 3", proc.stdout)
        self.assertNotIn("ignored", proc.stdout)
        self.assertIn("Total skill invocations: 4", proc.stdout)


class TestMalformedEntries(ChatLogsTestCase):
    @mock.patch.dict("os.environ", PYTHONINTMAXSTRDIGITS="4300")
    def test_json_decoder_limits_do_not_hide_valid_calls(self) -> None:
        cases = {
            "integer": '{"n":' + "9" * 4301 + "}",
            "nesting": "[" * 2000 + "]" * 2000,
        }
        for case, line in cases.items():
            with self.subTest(case=case):
                self.write_log(
                    [event([skill_call("alpha")]), line, event([skill_call("beta")])]
                )
                proc = self.run_cli("--all-tools")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stderr, "")
                self.assertIn("2 tool calls total", proc.stdout)
                self.assertIn("alpha: 1", proc.stdout)
                self.assertIn("beta: 1", proc.stdout)
                self.assertIn("Total skill invocations: 2", proc.stdout)

    def test_non_utf8_records_are_skipped(self):
        valid = [
            event([skill_call("alpha")]).encode("utf-8"),
            event([skill_call("béta")]).encode("utf-8"),
        ]
        corrupt = event([skill_call("bad")]).encode("utf-8").replace(b"bad", b"bad\xff")
        for bad_line in (b"\xff\xfe", corrupt, b"\xe2\x82"):
            for position in range(3):
                with self.subTest(bad_line=bad_line, position=position):
                    lines = valid.copy()
                    lines.insert(position, bad_line)
                    self.log.write_bytes(b"\n".join(lines))
                    proc = self.run_cli("--all-tools")
                    self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
                    self.assertEqual(proc.stderr, "")
                    self.assertIn("2 tool calls total", proc.stdout)
                    self.assertIn("skill: 2", proc.stdout)
                    self.assertIn("alpha: 1", proc.stdout)
                    self.assertIn("béta: 1", proc.stdout)
                    self.assertIn("Total skill invocations: 2", proc.stdout)

    def test_unhashable_name_and_skill_do_not_abort(self):
        self.write_log(
            [
                event([skill_call("good")]),
                # Valid JSON, but the functionCall values are unhashable.
                event([{"functionCall": {"name": []}}]),
                event(
                    [{"functionCall": {"name": "skill", "args": {"skill": ["bad"]}}}]
                ),
                event([skill_call("after")]),
            ]
        )
        proc = self.run_cli("--all-tools")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("Total skill invocations: 2", proc.stdout)
        self.assertIn("good: 1", proc.stdout)
        self.assertIn("after: 1", proc.stdout)
        self.assertNotIn("bad:", proc.stdout)

    def test_empty_function_call_is_not_an_unnamed_tool(self):
        self.write_log(
            [
                event([skill_call("good")]),
                event([{"functionCall": {}}]),
                event([skill_call("after")]),
            ]
        )
        proc = self.run_cli("--all-tools")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("2 tool calls total", proc.stdout)
        self.assertIn("skill: 2", proc.stdout)
        self.assertIn("Total skill invocations: 2", proc.stdout)

    def test_non_object_records_are_skipped(self):
        self.write_log(
            [
                "[1, 2]",
                '"a bare string"',
                json.dumps({"message": "user said hello"}),
                json.dumps({"message": {"parts": "not-a-list"}}),
                event([skill_call("after")]),
            ]
        )
        proc = self.run_cli("--all-tools")
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        self.assertIn("1 tool calls total", proc.stdout)
        self.assertIn("after: 1", proc.stdout)


class TestTopCounts(ChatLogsTestCase):
    def test_ties_at_cutoff_do_not_depend_on_encounter_order(self) -> None:
        parts = [
            skill_call("zulu"),
            skill_call("alpha"),
            skill_call("triage"),
            skill_call("triage"),
            {"functionCall": {"name": "write"}},
            {"functionCall": {"name": "read"}},
        ]
        for calls in (parts, parts[::-1]):
            with self.subTest(first=calls[0]):
                self.write_log([event(calls)])
                proc = self.run_cli("--all-tools", "--top", "2")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("6 tool calls total", proc.stdout)
                self.assertIn("  skill: 4\n  read: 1\n", proc.stdout)
                self.assertIn("  triage: 2\n  alpha: 1\n", proc.stdout)
                self.assertNotIn("  write:", proc.stdout)
                self.assertNotIn("  zulu:", proc.stdout)
                self.assertIn("Total skill invocations: 4", proc.stdout)

    def test_nonpositive_top_keeps_totals_without_rows(self) -> None:
        self.write_log([event([skill_call("alpha"), skill_call("zulu")])])
        for limit in ("0", "-1"):
            with self.subTest(limit=limit):
                proc = self.run_cli("--all-tools", "--top", limit)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn("\n  ", proc.stdout)
                self.assertIn("Total skill invocations: 2", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
