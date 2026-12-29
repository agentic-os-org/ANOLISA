#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Pin the qwenpaw-usage heartbeat docs to QwenPaw's HeartbeatConfig.

QwenPaw reads HEARTBEAT.md from <QWENPAW_WORKING_DIR>/workspaces/<agent_id>/
and runs heartbeat only when agent.json sets heartbeat.enabled=true.
Assertions anchor on schema values and JSON examples so rewording the
surrounding prose does not break them.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "ai" / "qwenpaw-usage" / "SKILL.md"
EVERY_RE = re.compile(
    r"^(?:(?P<hours>\d+)h)?(?:(?P<minutes>\d+)m)?(?:(?P<seconds>\d+)s)?$",
    re.IGNORECASE,
)
TARGETS = {"main", "last", "inbox"}
FIELDS = {"enabled", "every", "target", "timeoutSeconds", "activeHours"}
DEFAULTS = {
    "enabled": "false",
    "every": "6h",
    "target": "main",
    "timeoutSeconds": "300",
    "activeHours": "null",
    "activeHours.start": "08:00",
    "activeHours.end": "22:00",
}


def _text() -> str:
    return SKILL.read_text(encoding="utf-8")


def _tables(text: str) -> list[list[list[str]]]:
    tables, rows = [], []
    for line in text.splitlines():
        if line.startswith("|"):
            rows.append([c.strip() for c in line.strip().strip("|").split("|")])
        elif rows:
            tables.append(rows)
            rows = []
    if rows:
        tables.append(rows)
    return tables


def _field_table(text: str) -> dict[str, tuple[str, str, str]]:
    for rows in _tables(text):
        fields = {}
        for cells in rows:
            if len(cells) < 4 or not cells[0].startswith("`"):
                continue
            fields[cells[0].strip("`")] = (cells[1], cells[2].strip("`").strip('"'), cells[3])
        if set(DEFAULTS) <= set(fields):
            return fields
    raise AssertionError("heartbeat field table not found")


def _heartbeat_examples(text: str) -> list[dict]:
    out = []
    for block in re.findall(r"^```json\n(.*?)^```$", text, re.M | re.S):
        data = json.loads(block)
        if isinstance(data, dict) and isinstance(data.get("heartbeat"), dict):
            out.append(data["heartbeat"])
    return out


class HeartbeatDocsTests(unittest.TestCase):
    def test_heartbeat_location_and_config_layer(self):
        text = _text()
        self.assertRegex(text, r"~/.qwenpaw/workspaces/[<{][a-z_]+[>}]/HEARTBEAT\.md")
        self.assertNotIn("默认路径：`~/.qwenpaw/HEARTBEAT.md`", text)
        self.assertIn("workspaces/{agent_id}/agent.json", text)
        self.assertIn("agents.defaults.heartbeat", text)
        self.assertNotIn("全局默认**：`~/.qwenpaw/config.json`", text)

    def test_walkthrough_writes_workspace_file_and_enables_heartbeat(self):
        text = _text()
        self.assertIn("~/.qwenpaw/workspaces/default/HEARTBEAT.md", text)
        self.assertNotIn("cat > ~/.qwenpaw/HEARTBEAT.md", text)
        self.assertIn("workspaces/default/agent.json", text)
        self.assertIn("scripts/check_heartbeat.py", text)
        self.assertTrue(any(e.get("enabled") is True for e in _heartbeat_examples(text)))

    def test_weekday_step_rule_is_documented(self):
        text = _text()
        self.assertIn("单个星期数字带正步长（如 `6/2`）会转成 `sat/2`", text)
        self.assertIn("周字段的数字范围按转换后的星期跨度检查步长", text)

    def test_checker_documents_single_component_validation(self):
        text = _text()
        self.assertIn("--agent-id", text)
        self.assertIn("QWENPAW_HEARTBEAT_FILE", text)
        self.assertIn("workspaces/", text)
        self.assertIn("单个目录名", text)
        self.assertIn("路径分隔符", text)

    def test_heartbeat_vs_cron_table_lists_inbox_delivery(self):
        tables = [
            table for table in _tables(_text())
            if not any(row and row[0].startswith("`") for row in table)
        ]
        cells = [c for table in tables for row in table for c in row]
        self.assertTrue(
            any(all(target in cell for target in TARGETS) for cell in cells),
            "no table cell lists main, last and inbox",
        )

    def test_field_table_documents_schema_and_defaults(self):
        rows = _field_table(_text())
        for field, default in DEFAULTS.items():
            self.assertEqual(rows[field][1], default, field)
            self.assertTrue(rows[field][2], field)

    def test_examples_match_reference_schema(self):
        examples = _heartbeat_examples(_text())
        self.assertGreaterEqual(len(examples), 2)
        for example in examples:
            self.assertTrue(set(example) <= FIELDS, example)
            self.assertIs(example.get("enabled"), True, example)
            every = example["every"].strip()
            self.assertTrue(
                len(every.split()) == 5
                or (EVERY_RE.match(every) and any(every)),
                example,
            )
            self.assertIn(example["target"], TARGETS)
            if "timeoutSeconds" in example:
                self.assertIsInstance(example["timeoutSeconds"], int)
                self.assertTrue(1 <= example["timeoutSeconds"] <= 3600)
            hours = example.get("activeHours")
            if hours is not None:
                self.assertEqual(set(hours), {"start", "end"})
                for key in ("start", "end"):
                    self.assertRegex(hours[key], r"^(?:[01]\d|2[0-3]):[0-5]\d$")


if __name__ == "__main__":
    unittest.main()
