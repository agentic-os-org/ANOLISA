"""Run the AgentSight audit example with a CLI stub and actual JSON parsing."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / "devops/sysom-agentsight/SKILL.md"
AUDIT = (
    GUIDE.read_text(encoding="utf-8").split("# 审计查询\n", 1)[1].split("\n---\n", 1)[0]
)
BASH = shutil.which("bash") if os.name == "posix" else None


def example(language: str) -> str:
    [block] = re.findall(rf"```{language}\n(.*?)\n```", AUDIT, re.DOTALL)
    return block


def run_count(reply: str, status: int = 0) -> subprocess.CompletedProcess[str]:
    # Keep the real CLI off PATH, even if it is installed on the test host.
    stub = """
agentsight() {
    printf '%s\\n' "$@" >&2
    printf '%s' "$REPLY"
    return "$STATUS"
}
python3() { "$PYTHON" "$@"; }
"""
    return subprocess.run(
        [BASH, "-c", stub + example("bash")],
        env={
            "PATH": "/dev/null",
            "PYTHON": sys.executable,
            "REPLY": reply,
            "STATUS": str(status),
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )


class AuditExamplesTests(unittest.TestCase):
    def test_event_example_is_an_array_of_calls(self) -> None:
        rows = json.loads(example("json"))
        self.assertIsInstance(rows, list)
        self.assertTrue(rows)
        self.assertEqual(rows[0]["event_type"], "llm_call")
        self.assertIsInstance(rows[0]["extra"]["input_tokens"], int)


@unittest.skipUnless(BASH, "the audit count recipe requires Bash on POSIX")
class AuditCountTests(unittest.TestCase):
    def test_count_filters_by_process_and_event_type(self) -> None:
        rows = json.loads(example("json"))
        result = run_count(json.dumps(rows * 2))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"{len(rows) * 2}\n")
        self.assertEqual(
            result.stderr.splitlines(),
            [
                "audit",
                "--last",
                "24",
                "--pid",
                str(rows[0]["pid"]),
                "--type",
                "llm",
                "--json",
            ],
        )

    def test_empty_list_counts_as_zero(self) -> None:
        result = run_count("[]")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "0\n")

    def test_failed_or_unexpected_reply_does_not_print_a_count(self) -> None:
        for reply, status in (
            (example("json"), 7),
            ('{"total_llm_calls": 42}', 0),
            ("", 0),
            ("[{", 0),
        ):
            with self.subTest(reply=reply):
                result = run_count(reply, status)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                if status:
                    self.assertEqual(result.returncode, status)
