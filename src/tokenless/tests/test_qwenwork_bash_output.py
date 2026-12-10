"""Regression tests for QwenWork's native Bash full-output link."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMMON_HOOKS = os.path.join(ROOT, "adapters", "tokenless", "common", "hooks")
ADAPTERS = os.path.join(ROOT, "adapters", "tokenless")
sys.path.insert(0, COMMON_HOOKS)
sys.path.insert(0, ADAPTERS)

import hook_dispatch
import hook_runtime

qwenwork = hook_dispatch.load_adapter("qwenwork")


class QwenWorkBashOutputTests(unittest.TestCase):
    def run_post_tool(
        self,
        tool_name: str,
        preview: str,
        platform: str,
    ) -> tuple[dict, mock.Mock]:
        payload = {
            "tool_name": tool_name,
            "tool_response": {"stdout": preview, "stderr": "", "exit_code": 0},
            "tool_input": {"command": "cat output.log"},
            "session_id": "test-session",
            "tool_use_id": "test-call",
        }
        if tool_name.startswith("mcp__workspace__"):
            payload["tool_response"] = [{"type": "text", "text": preview}]
            payload["cwd"] = os.getcwd()

        output = io.StringIO()
        compression = mock.Mock(
            return_value={"disposition": "applied", "output": "compressed"}
        )
        patches = [
            mock.patch.object(qwenwork.sys, "platform", platform),
            mock.patch.object(hook_runtime, "run_compress", compression),
            mock.patch.object(hook_runtime, "resolve_binary", return_value="tokenless"),
            mock.patch.object(hook_runtime, "build_post_tool_request", return_value={}),
            mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
            mock.patch.object(sys, "stdout", output),
        ]
        if tool_name.startswith("mcp__workspace__"):
            patches.append(
                mock.patch.object(
                    qwenwork, "resolve_data_directory", return_value=os.getcwd()
                )
            )

        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"QODER_PLUGIN_ROOT": "", "TOKENLESS_DATA_DIR": directory}
        ), mock.patch.multiple(qwenwork, _QWENWORK_RECOVERY=None), ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            hook_runtime.post_tool(qwenwork, "qwenwork")
        output.seek(0)
        return json.loads(output.getvalue()), compression

    def assert_native_passthrough(self, preview: str) -> None:
        output = io.StringIO()
        compression = mock.Mock()

        def stop_without_replacing() -> None:
            print("{}")
            raise SystemExit(0)

        with (
            mock.patch.object(qwenwork.sys, "platform", "darwin"),
            mock.patch.object(qwenwork, "skip", side_effect=stop_without_replacing),
            mock.patch.object(hook_runtime, "run_compress", compression),
            mock.patch.object(hook_runtime, "resolve_binary", return_value="tokenless"),
            mock.patch.object(hook_runtime, "build_post_tool_request", return_value={}),
            mock.patch.object(
                sys,
                "stdin",
                io.StringIO(
                    json.dumps(
                        {
                            "tool_name": "Bash",
                            "tool_response": {
                                "stdout": preview,
                                "stderr": "",
                                "exit_code": 0,
                            },
                            "session_id": "test-session",
                            "tool_use_id": "test-call",
                        }
                    )
                ),
            ),
            mock.patch.object(sys, "stdout", output),
            self.assertRaises(SystemExit),
        ):
            hook_runtime.post_tool(qwenwork, "qwenwork")
        compression.assert_not_called()
        self.assertEqual(output.getvalue(), "{}\n")

    def test_utf8_byte_limit_boundary(self) -> None:
        below_limit = "汉" * 5461
        self.assertEqual(len(below_limit.encode("utf-8")), 16383)
        _, compression = self.run_post_tool("Bash", below_limit, "darwin")
        compression.assert_called_once()

        at_limit = "汉" * 5461 + "a"
        self.assertEqual(len(at_limit.encode("utf-8")), 16384)
        self.assert_native_passthrough(at_limit)

    def test_line_limit_boundary(self) -> None:
        at_limit = "x\n" * 1999 + "x"
        _, compression = self.run_post_tool("Bash", at_limit, "darwin")
        compression.assert_called_once()

        over_limit = "x\n" * 2000 + "x"
        self.assert_native_passthrough(over_limit)

    def test_short_native_bash_output_still_compresses(self) -> None:
        result, compression = self.run_post_tool("Bash", "short output " * 40, "darwin")
        compression.assert_called_once()
        self.assertEqual(
            result["hookSpecificOutput"]["updatedToolOutput"], "compressed"
        )

    def test_large_workspace_shell_output_still_compresses(self) -> None:
        byte_large = "x" * 16384
        line_large = "x\n" * 2000 + "x"
        for preview in (byte_large, line_large):
            with self.subTest(length=len(preview)):
                result, compression = self.run_post_tool(
                    "mcp__workspace__bash", preview, "darwin"
                )
                compression.assert_called_once()
                self.assertEqual(
                    result["hookSpecificOutput"]["updatedToolOutput"], "compressed"
                )

    def test_non_macos_native_output_keeps_existing_compression(self) -> None:
        result, compression = self.run_post_tool("Bash", "x" * 16384, "linux")
        compression.assert_called_once()
        self.assertEqual(
            result["hookSpecificOutput"]["updatedToolOutput"], "compressed"
        )


if __name__ == "__main__":
    unittest.main()
