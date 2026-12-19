#!/usr/bin/env python3
"""Fail-open contract tests for the Codex PreToolUse rewrite hook.

The hook's documented contract is fail-open: "all error paths exit 0 with
empty stdout (passthrough)". A payload whose ``tool_input`` decodes to
something other than a JSON object (a list, a number, a plain string, or a
JSON string encoding one of those) has no ``command`` field to rewrite, so it
belongs on that silent path. Upstream, the hook dereferenced the decoded
value with ``.get()`` and crashed with ``AttributeError`` (exit 1), and a
non-string ``command`` only survived through the subprocess call's broad
``except``. These tests pin both nested shapes to the silent pass-through,
and keep the happy path (a dict with a string command) applying the rewrite.

The hook is driven through its real script with a ``tokenless`` stub on PATH
that records the PreTool request and answers with a fixed Core result, so the
payload parsing and the Core contract are under test.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REWRITE_HOOK = (
    TESTS_DIR.parent
    / "adapters"
    / "tokenless"
    / "codex"
    / "scripts"
    / "rewrite-hook"
)

ANCHORED = (
    "env TOKENLESS_AGENT_ID=codex TOKENLESS_SESSION_ID=session "
    "TOKENLESS_TOOL_USE_ID=call TOKENLESS_DATA_DIR=/tmp/tokenless "
    "/stub/tokenless rtk grep --count error log"
)
STABLE = "/stub/tokenless rtk grep --count error log"

# Answers `tokenless compress` with RESULT (a JSON Core result, default a
# rewrite of the request's arguments) and records the request in REQUEST_LOG.
TOKENLESS_STUB = f"""#!{sys.executable}
import json, os, sys
if sys.argv[1:] != ["compress"]:
    sys.exit(2)
request = json.load(sys.stdin)
with open(os.environ["REQUEST_LOG"], "w", encoding="utf-8") as log:
    json.dump(request, log)
result = os.environ.get("RESULT")
if result is None:
    arguments = dict(request["input"]["arguments"], command={ANCHORED!r})
    result = json.dumps({{
        "arguments": arguments,
        "action": "replace_arguments",
        "output_optimization": "rtk",
    }})
print(json.dumps({{
    "protocol_version": 2,
    "operation": "pre_tool",
    "result": json.loads(result),
}}))
"""


class CodexRewriteHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        tokenless = bin_dir / "tokenless"
        tokenless.write_text(TOKENLESS_STUB)
        tokenless.chmod(
            tokenless.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        )
        self.request_log = root / "request.json"
        # Runtime detection and a declared agent id would only change
        # attribution, not the parsing under test; strip them so the runs are
        # deterministic on machines that happen to export them.
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("COSH_NG_VERSION", "COSH_RUNTIME", "TOKENLESS_AGENT_ID")
        }
        self.env = {
            **env,
            "HOME": str(root / "home"),
            "PATH": f"{bin_dir}:{env.get('PATH', '')}",
            "REQUEST_LOG": str(self.request_log),
        }
        (root / "home").mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_hook(self, payload: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(REWRITE_HOOK)],
            input=payload,
            capture_output=True,
            text=True,
            env=self.env,
            timeout=15,
            check=False,
        )

    def test_non_object_tool_input_passes_through_silently(self) -> None:
        # Every shape decodes to a value without a "command" field: a bare
        # list/int, and JSON strings encoding a list, a number, or plain text.
        payloads = (
            '{"tool_name": "Bash", "tool_input": ["ls"]}',
            '{"tool_name": "Bash", "tool_input": 7}',
            '{"tool_name": "Bash", "tool_input": "[\\"ls\\"]"}',
            '{"tool_name": "Bash", "tool_input": "42"}',
            '{"tool_name": "Bash", "tool_input": "\\"plain text\\""}',
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                proc = self.run_hook(payload)
                self.assertEqual(proc.returncode, 0, msg=f"stderr:\n{proc.stderr}")
                self.assertEqual(proc.stdout, "", msg=f"stdout:\n{proc.stdout}")

    def test_non_string_command_passes_through_silently(self) -> None:
        proc = self.run_hook('{"tool_name": "Bash", "tool_input": {"command": 42}}')
        self.assertEqual(proc.returncode, 0, msg=f"stderr:\n{proc.stderr}")
        self.assertEqual(proc.stdout, "", msg=f"stdout:\n{proc.stdout}")

    def test_object_tool_input_with_command_still_applies_rewrite(self) -> None:
        payload = json.dumps(
            {
                "session_id": "session-1",
                "tool_use_id": "call-1",
                "tool_name": "Bash",
                "tool_input": {"command": "grep error log", "timeout": 30},
            }
        )
        proc = self.run_hook(payload)
        self.assertEqual(proc.returncode, 0, msg=f"stderr:\n{proc.stderr}")
        envelope = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertEqual(envelope["hookEventName"], "PreToolUse")
        self.assertEqual(envelope["permissionDecision"], "allow")
        self.assertEqual(envelope["updatedInput"], {"command": STABLE, "timeout": 30})
        request = json.loads(self.request_log.read_text())
        self.assertEqual(
            request,
            {
                "protocol_version": 2,
                "operation": "pre_tool",
                "attribution": {
                    "agent_id": "codex",
                    "session_id": "session-1",
                    "tool_use_id": "call-1",
                },
                "input": {
                    "tool_name": "Bash",
                    "arguments": {"command": "grep error log", "timeout": 30},
                    "command_field": "command",
                    "capabilities": {
                        "replace_arguments": True,
                        "block_and_suggest": False,
                        "post_tool_replacement": "none",
                    },
                },
            },
        )

    def test_json_encoded_object_tool_input_still_applies_rewrite(self) -> None:
        # Codex serializes tool_input as a JSON string in some protocol
        # versions; a JSON string of an OBJECT must keep working.
        payload = json.dumps(
            {
                "tool_name": "Bash",
                "tool_input": json.dumps({"command": "grep error log"}),
            }
        )
        proc = self.run_hook(payload)
        self.assertEqual(proc.returncode, 0, msg=f"stderr:\n{proc.stderr}")
        envelope = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertEqual(envelope["updatedInput"], {"command": STABLE})


    def test_attribution_prefix_is_removed_and_rtk_proxy_remains(self) -> None:
        payload = json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "ssh user@host true && gh pr view 1"}}
        )
        rewritten = (
            "env TOKENLESS_AGENT_ID=codex TOKENLESS_SESSION_ID='sess id' "
            "TOKENLESS_TOOL_USE_ID=call-1 TOKENLESS_DATA_DIR='/data dir' "
            "TOKENLESS_RTK_RUN_ID=abc TOKENLESS_RTK_ORDINAL=0 "
            "/stub/tokenless rtk ssh user@host true && "
            "env TOKENLESS_AGENT_ID=codex TOKENLESS_SESSION_ID=session "
            "TOKENLESS_TOOL_USE_ID=call-2 TOKENLESS_DATA_DIR=/tmp/tokenless "
            "/stub/tokenless rtk gh pr view 1"
        )
        self.env["RESULT"] = json.dumps(
            {
                "arguments": {"command": rewritten},
                "action": "replace_arguments",
                "output_optimization": "rtk",
            }
        )
        proc = self.run_hook(payload)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        command = json.loads(proc.stdout)["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertNotIn("env ", command)
        self.assertNotIn("TOKENLESS_", command)
        self.assertEqual(
            command,
            "/stub/tokenless rtk ssh user@host true && /stub/tokenless rtk gh pr view 1",
        )

    def test_core_passthrough_or_failure_exits_silently(self) -> None:
        payload = json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "grep error log"}}
        )
        passthrough = {
            "arguments": {"command": "grep error log"},
            "action": "passthrough",
            "output_optimization": "none",
        }
        for result in (
            json.dumps(passthrough),
            # A rewrite Core did not attribute to RTK is not this hook's to apply.
            json.dumps(
                dict(passthrough, action="replace_arguments", arguments={"command": "x"})
            ),
            "not json",
        ):
            with self.subTest(result=result):
                self.env["RESULT"] = result
                proc = self.run_hook(payload)
                self.assertEqual(proc.returncode, 0, msg=f"stderr:\n{proc.stderr}")
                self.assertEqual(proc.stdout, "", msg=f"stdout:\n{proc.stdout}")


if __name__ == "__main__":
    unittest.main()
