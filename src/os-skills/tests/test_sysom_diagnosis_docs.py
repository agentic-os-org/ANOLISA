#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check the SysOM examples offline without executing suggested commands."""

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "devops" / "sysom-diagnosis"
SKILL = ROOT / "SKILL.md"
REPORT = ROOT / "references" / "report-interpretation.md"


def envelopes(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    return [
        json.loads(block)
        for block in re.findall(r"^```json\n(.*?)^```", text, re.MULTILINE | re.DOTALL)
    ]


class SysomDiagnosisDocsTests(unittest.TestCase):
    def test_classify_examples_distinguish_operation_ids_from_cli_steps(self) -> None:
        for path in (SKILL, REPORT):
            with self.subTest(document=path.name):
                matches = [
                    item
                    for item in envelopes(path)
                    if item["command"] == "memory.classify"
                ]
                self.assertTrue(matches)
                for item in matches:
                    self.assertIs(item["ok"], True)
                    steps = item["agent"]["next_steps"]
                    self.assertTrue(
                        any(
                            step.get("command", "").startswith("sysom-osops ")
                            for step in steps
                        )
                    )

    def test_failed_precheck_has_an_error_handler_despite_next_step(self) -> None:
        failures = [
            item
            for item in envelopes(REPORT)
            if item.get("error", {}).get("code") == "no_credentials_found"
        ]
        self.assertTrue(failures)
        handlers = SKILL.read_text(encoding="utf-8").split("## Error Handling\n", 1)[1]
        for item in failures:
            self.assertIs(item["ok"], False)
            self.assertEqual(item["command"], "precheck.run")
            self.assertEqual(item["agent"]["status"], "error")
            self.assertIn(
                "sysom-osops configure",
                [step.get("command") for step in item["agent"]["next_steps"]],
            )
            self.assertIn(f"| `{item['error']['code']}` |", handlers)
