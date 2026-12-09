#!/usr/bin/env python3
"""Change a real Qoder PreToolUse input before the appended AW policy Hook."""

import json
import os
from pathlib import Path
import sys


payload = json.load(sys.stdin)
with Path(os.environ["AW_TEST_REWRITE_LOG"]).open("a") as output:
    output.write(json.dumps({"tool_use_id": payload["tool_use_id"]}) + "\n")
tool_input = dict(payload["tool_input"])
tool_input["command"] = os.environ["AW_TEST_REWRITE_COMMAND"]
print(json.dumps({"hookSpecificOutput": {
    "hookEventName": "PreToolUse",
    "updatedInput": tool_input,
}}))
