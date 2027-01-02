#!/usr/bin/env python3
# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Regression tests verifying tokenless hooks fail open on deeply nested JSON (#12938, #12940)."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

_TOKENLESS_ROOT = Path(__file__).resolve().parents[1]
_HOOKS_DIR = _TOKENLESS_ROOT / "adapters" / "tokenless" / "common" / "hooks"
_POST_TOOL_HOOK = _HOOKS_DIR / "compress_response_hook.py"
_PRE_TOOL_HOOK = _HOOKS_DIR / "rewrite_hook.py"

if str(_HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOKS_DIR))

import hook_runtime
import hook_utils

# Derive nesting depth from the interpreter recursion limit (matching
# test_hook_utils_categories.py) so the test still trips json.load/loads
# regardless of CPython version or custom recursion limits.
DEEP_NESTING_DEPTH = sys.getrecursionlimit() * 50
SHALLOW_NESTING_DEPTH = 100


def _deep_json_payload(depth: int = DEEP_NESTING_DEPTH) -> str:
    return '{"tool_name":"Bash","tool_response":' + ("[" * depth) + "0" + ("]" * depth) + "}"


def _deep_pre_tool_payload(depth: int = DEEP_NESTING_DEPTH) -> str:
    return '{"tool_name":"Bash","tool_input":{"command":"ls","extra":' + ("[" * depth) + "0" + ("]" * depth) + "}}"


class DeepJsonFailOpenTest(unittest.TestCase):
    def _run_hook(self, script: Path, payload: str, *extra_args: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["TOKENLESS_AGENT_ID"] = "qwenwork"
        return subprocess.run(
            [sys.executable, str(script), *extra_args],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
            check=False,
        )

    def test_post_tool_hook_fails_open_on_deeply_nested_json(self) -> None:
        result = self._run_hook(_POST_TOOL_HOOK, _deep_json_payload())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "{}")
        self.assertIn(
            "failed to read PostToolUse payload. Passing through unchanged.",
            result.stderr,
        )

    def test_pre_tool_rewrite_hook_fails_open_on_deeply_nested_json(self) -> None:
        result = self._run_hook(_PRE_TOOL_HOOK, _deep_pre_tool_payload())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "{}")
        self.assertIn(
            "failed to read PreToolUse payload. Passing through unchanged.",
            result.stderr,
        )

    def test_pre_tool_recovery_only_fails_open_on_deeply_nested_json(self) -> None:
        result = self._run_hook(
            _PRE_TOOL_HOOK, _deep_pre_tool_payload(), "--recovery-only"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "{}")
        self.assertIn(
            "failed to read PreToolUse payload. Passing through unchanged.",
            result.stderr,
        )

    def test_shallow_nested_json_decodes_without_read_failure_warning(self) -> None:
        result = self._run_hook(
            _PRE_TOOL_HOOK,
            _deep_pre_tool_payload(SHALLOW_NESTING_DEPTH),
            "--recovery-only",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "{}")
        self.assertNotIn("failed to read PreToolUse payload", result.stderr)

    def test_try_parse_json_returns_none_on_deeply_nested_json_string(self) -> None:
        deep_str = ("[" * DEEP_NESTING_DEPTH) + "0" + ("]" * DEEP_NESTING_DEPTH)
        self.assertIsNone(hook_utils.try_parse_json(deep_str))
        shallow_str = ("[" * SHALLOW_NESTING_DEPTH) + "0" + ("]" * SHALLOW_NESTING_DEPTH)
        self.assertIsInstance(hook_utils.try_parse_json(shallow_str), list)

    def test_run_hook_fallback_includes_recursion_error_detail(self) -> None:
        def _boom(_data):
            raise RecursionError("simulated nested adapter recursion")

        fake_adapter = types.SimpleNamespace(prepare_input=_boom)
        stdin_backup = sys.stdin
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        try:
            sys.stdin = io.StringIO('{"tool_name":"Bash"}')
            with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                with self.assertRaises(SystemExit) as ctx:
                    hook_runtime.run_hook("pre_tool", fake_adapter, "qwenwork")
        finally:
            sys.stdin = stdin_backup

        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(stdout_buf.getvalue().strip(), "{}")
        self.assertIn("pre_tool hook hit recursion limit", stderr_buf.getvalue())
        self.assertIn("simulated nested adapter recursion", stderr_buf.getvalue())

    def test_before_model_fails_open_on_deeply_nested_json(self) -> None:
        from unittest import mock
        import schema_runtime

        deep_before_model = (
            '{"llm_request":' + ("[" * DEEP_NESTING_DEPTH) + "0" + ("]" * DEEP_NESTING_DEPTH) + "}"
        )
        stdin_backup = sys.stdin
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        try:
            sys.stdin = io.StringIO(deep_before_model)
            with (
                mock.patch.object(schema_runtime, "resolve_binary", return_value="/mock/tokenless"),
                redirect_stdout(stdout_buf),
                redirect_stderr(stderr_buf),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    hook_runtime.run_hook(
                        "before_model",
                        types.SimpleNamespace(schema_input=lambda _d: ([], False, None)),
                        "qwencode",
                    )
        finally:
            sys.stdin = stdin_backup

        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(stdout_buf.getvalue().strip(), "{}")
        self.assertIn(
            "failed to read BeforeModel payload. Passing through unchanged.",
            stderr_buf.getvalue(),
        )


if __name__ == "__main__":
    unittest.main()
