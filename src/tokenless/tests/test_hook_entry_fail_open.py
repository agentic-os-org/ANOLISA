#!/usr/bin/env python3
"""Unexpected hook failures keep the host tool call fail-open."""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HOOKS_DIR = (
    Path(__file__).resolve().parent.parent
    / "adapters"
    / "tokenless"
    / "common"
    / "hooks"
)
sys.path.insert(0, str(HOOKS_DIR))

import hook_entry


def _run_main(operation: str, stdin_text: str, *, run_hook=None, load_adapter=None):
    """Run hook_entry.main with isolated stdin/stdout and adapter discovery."""
    stdout = io.StringIO()
    stderr = io.StringIO()
    adapter = mock.Mock()
    load_patch = (
        mock.patch("hook_dispatch.load_adapter", side_effect=load_adapter)
        if load_adapter is not None
        else mock.patch("hook_dispatch.load_adapter", return_value=adapter)
    )
    run_patch = (
        mock.patch.object(hook_entry, "run_hook", side_effect=run_hook)
        if run_hook is not None
        else mock.patch.object(hook_entry, "run_hook")
    )
    with mock.patch.object(sys, "stdin", io.StringIO(stdin_text)), \
         mock.patch("hook_dispatch.resolve_agent_id", return_value="test-agent"), \
         load_patch, run_patch, redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            hook_entry.main(operation)
        except SystemExit as exit_error:
            return exit_error.code, stdout.getvalue(), stderr.getvalue()
    return None, stdout.getvalue(), stderr.getvalue()


class HookEntryFailOpenTest(unittest.TestCase):
    def test_runtime_exception_returns_empty_hook_response(self):
        code, stdout, stderr = _run_main(
            "pre_tool",
            "{}",
            run_hook=TypeError("null session"),
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout), {})
        self.assertIn(
            "Hook execution failed (TypeError: null session). Passing through unchanged.",
            stderr,
        )

    def test_adapter_load_failure_returns_empty_hook_response(self):
        code, stdout, stderr = _run_main(
            "pre_tool",
            "{}",
            load_adapter=TypeError("bad adapter"),
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout), {})
        self.assertIn("Hook adapter unavailable", stderr)
        self.assertIn("Passing through unchanged.", stderr)

    def test_non_string_host_identifiers_are_empty_strings_for_runtime(self):
        seen = {}

        def capture(operation, adapter, agent_id):
            seen["payload"] = json.loads(sys.stdin.read())

        payload = {
            "session_id": None,
            "tool_use_id": 42,
            "tool_call_id": ["not", "a", "string"],
            "toolCallId": True,
            "tool_name": "Bash",
            "tool_response": "ok",
        }
        code, _, _ = _run_main(
            "post_tool",
            json.dumps(payload),
            run_hook=capture,
        )
        self.assertIsNone(code)
        self.assertEqual(seen["payload"]["session_id"], "")
        self.assertEqual(seen["payload"]["tool_use_id"], "42")
        self.assertEqual(seen["payload"]["tool_call_id"], "")
        self.assertEqual(seen["payload"]["toolCallId"], "")
        self.assertEqual(seen["payload"]["tool_response"], "ok")

    def test_valid_identifiers_are_preserved(self):
        seen = {}

        def capture(operation, adapter, agent_id):
            seen["payload"] = json.loads(sys.stdin.read())

        payload = {
            "session_id": "session-1",
            "tool_use_id": "call-1",
            "tool_call_id": "call-2",
            "toolCallId": "call-3",
            "tool_name": "Bash",
        }
        code, _, _ = _run_main(
            "post_tool",
            json.dumps(payload),
            run_hook=capture,
        )
        self.assertIsNone(code)
        self.assertEqual(seen["payload"], payload)

    def test_invalid_json_is_passed_through_verbatim(self):
        raw = "not json at all"

        seen = {}

        def read_capture(operation, adapter, agent_id):
            seen["raw"] = sys.stdin.read()

        code, _, _ = _run_main("pre_tool", raw, run_hook=read_capture)
        self.assertIsNone(code)
        self.assertEqual(seen["raw"], raw)

    def test_non_dict_payload_is_passed_through_verbatim(self):
        raw = "[1, 2, 3]"
        seen = {}

        def read_capture(operation, adapter, agent_id):
            seen["raw"] = sys.stdin.read()

        code, _, _ = _run_main("pre_tool", raw, run_hook=read_capture)
        self.assertIsNone(code)
        self.assertEqual(seen["raw"], raw)

    def test_system_exit_from_run_hook_propagates(self):
        code, stdout, _ = _run_main(
            "pre_tool",
            "{}",
            run_hook=SystemExit(3),
        )
        self.assertEqual(code, 3)
        self.assertEqual(stdout, "")

    def test_distinct_non_string_identifiers_remain_distinct(self):
        seen = {}

        def capture(operation, adapter, agent_id):
            seen["payload"] = json.loads(sys.stdin.read())

        payload = {"session_id": 12345, "tool_use_id": 67890}
        code, _, _ = _run_main("post_tool", json.dumps(payload), run_hook=capture)
        self.assertIsNone(code)
        self.assertEqual(seen["payload"], {"session_id": "12345", "tool_use_id": "67890"})
        payload = {"session_id": 12345, "tool_use_id": 1}
        code, _, _ = _run_main("post_tool", json.dumps(payload), run_hook=capture)
        self.assertIsNone(code)
        self.assertEqual(seen["payload"], {"session_id": "12345", "tool_use_id": "1"})

    def test_early_exit_does_not_read_stdin(self):
        class CountingStdin:
            def __init__(self):
                self.reads = 0

            def read(self, *_args):
                self.reads += 1
                return "{}"

        stream = CountingStdin()
        with mock.patch.object(sys, "stdin", stream), \
             mock.patch.object(hook_entry, "run_hook", lambda *_: None), \
             mock.patch("hook_dispatch.load_adapter", return_value=mock.Mock()), \
             mock.patch("hook_dispatch.resolve_agent_id", return_value="test-agent"):
            hook_entry.main("pre_tool")
        self.assertEqual(stream.reads, 0)


if __name__ == "__main__":
    unittest.main()
