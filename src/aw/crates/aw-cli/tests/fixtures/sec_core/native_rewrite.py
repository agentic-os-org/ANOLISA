#!/usr/bin/env python3
"""Change a real Qoder PreToolUse input before the appended AW policy Hook."""

import json
from pathlib import Path
import sys


case = Path(__file__).parent
payload = json.load(sys.stdin)
with (case / "rewrite.jsonl").open("a") as output:
    output.write(json.dumps({"tool_use_id": payload["tool_use_id"]}) + "\n")
tool_input = dict(payload["tool_input"])
tool_input["command"] = (case / "rewrite-command.txt").read_text()
print(json.dumps({"hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "updatedInput": tool_input,
}}))
