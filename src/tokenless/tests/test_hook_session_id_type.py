#!/usr/bin/env python3
"""Regression tests for non-string / null host session_id & tool_use_id handling."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TOKENLESS_ROOT = Path(__file__).resolve().parents[1]
HOOKS_DIR = TOKENLESS_ROOT / "adapters" / "tokenless" / "common" / "hooks"
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import hook_runtime  # noqa: E402
import hook_utils  # noqa: E402
import result_utils  # noqa: E402
import schema_runtime  # noqa: E402


class TestHookNonStringIdentifiers(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._orig_state_dir = hook_utils._OPTIMIZATION_STATE_DIR
        self._orig_marker = schema_runtime._NO_TOOLS_WARN_MARKER
        hook_utils._OPTIMIZATION_STATE_DIR = str(Path(self._tmp.name) / "hook-state")
        schema_runtime._NO_TOOLS_WARN_MARKER = str(Path(self._tmp.name) / "nowarn-session")
        self.addCleanup(self._restore)

    def _restore(self):
        hook_utils._OPTIMIZATION_STATE_DIR = self._orig_state_dir
        schema_runtime._NO_TOOLS_WARN_MARKER = self._orig_marker

    def test_optimization_state_and_attribution_ignore_non_str_ids(self):
        for bad_sid in (None, 123, ["s"], {"id": 1}):
            hook_utils.mark_rtk_optimized("claude-code", bad_sid, "call-1")
            self.assertEqual(
                hook_utils.consume_output_optimization("claude-code", bad_sid, "call-1"),
                "rtk",
            )
            req = hook_utils.build_pre_tool_request(
                {"command": "ls"}, "claude-code", "Bash", "command", session_id=bad_sid, tool_use_id="call-1"
            )
            self.assertNotIn("session_id", req["attribution"])

    def _dummy_adapter(self):
        return SimpleNamespace(
            prepare_input=lambda d: d,
            tool_call_id=lambda d: d.get("tool_use_id", "call-1"),
            pre_tool_input=lambda d: (d.get("tool_name", "Bash"), None),
            pre_tool_output=lambda args: {"updatedInput": args},
            response=lambda d: result_utils.ToolResult(
                value=d.get("tool_response", ""),
                envelope=None,
                field=None,
                origin="command_output",
                command="ls",
                status="success",
                replace_output=True,
                replace_with_text=True,
            ),
            is_retrieve_result=lambda *_a: False,
            recovery_available=lambda: False,
            diagnostic_output=lambda msg: {"msg": msg},
            response_output=lambda _d, _r, out, _msg: {"output": out},
            schema_input=lambda d: ([], False, None),
            schema_missing_message=lambda _d: "missing tools",
            notice_output=lambda msg: {"notice": msg},
        )

    def test_pre_tool_and_post_tool_survive_null_or_int_session_id(self):
        adapter = self._dummy_adapter()
        for bad_sid in (None, 42):
            pre_payload = json.dumps(
                {"tool_name": "Bash", "tool_input": {"command": "git status"}, "session_id": bad_sid, "tool_use_id": "t1"}
            )
            stdout_buf = io.StringIO()
            with (
                mock.patch.object(sys, "stdin", io.StringIO(pre_payload)),
                mock.patch.object(sys, "stdout", stdout_buf),
                mock.patch.object(hook_runtime, "resolve_binary", return_value="/usr/bin/tokenless"),
                mock.patch.object(
                    hook_runtime,
                    "run_compress",
                    return_value={
                        "action": "replace_arguments",
                        "output_optimization": "rtk",
                        "arguments": {"command": "rtk git status"},
                    },
                ),
            ):
                hook_runtime.pre_tool(adapter, "claude-code")
            self.assertIn("rtk git status", stdout_buf.getvalue())

            post_payload = json.dumps(
                {"tool_name": "Bash", "tool_input": {"command": "git status"}, "tool_response": "clean", "session_id": bad_sid, "tool_use_id": "t1"}
            )
            post_out = io.StringIO()
            with (
                mock.patch.object(sys, "stdin", io.StringIO(post_payload)),
                mock.patch.object(sys, "stdout", post_out),
                mock.patch.object(hook_runtime, "resolve_binary", return_value="/usr/bin/tokenless"),
                mock.patch.object(
                    hook_runtime,
                    "run_compress",
                    return_value={"disposition": "applied", "output": "ok"},
                ),
            ):
                hook_runtime.post_tool(adapter, "claude-code")
            self.assertEqual(json.loads(post_out.getvalue()), {"output": "ok"})

    def test_schema_runtime_session_warn_key_handles_null_and_int(self):
        self.assertEqual(schema_runtime._session_warn_key(None), "<no-session>")
        self.assertEqual(schema_runtime._session_warn_key(123), "<no-session>")
        self.assertEqual(schema_runtime._session_warn_key("  sess-1  "), "sess-1")

        adapter = self._dummy_adapter()
        payload = json.dumps({"session_id": None})
        out = io.StringIO()
        with (
            mock.patch.object(sys, "stdin", io.StringIO(payload)),
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(schema_runtime, "resolve_binary", return_value="/usr/bin/tokenless"),
            self.assertRaises(SystemExit) as cm,
        ):
            schema_runtime.before_model(adapter, "claude-code")
        self.assertEqual(cm.exception.code, 0)
        warned = Path(schema_runtime._NO_TOOLS_WARN_MARKER).read_text(encoding="utf-8")
        self.assertEqual(warned.strip(), "<no-session>")


if __name__ == "__main__":
    unittest.main()
