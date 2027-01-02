"""Explicit host failures must reach the shared PostTool request as failures."""

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ADAPTERS = Path(__file__).resolve().parents[1] / "adapters/tokenless"
sys.path[:0] = [str(ADAPTERS / "common/hooks"), str(ADAPTERS)]

import hook_runtime
from hook_dispatch import load_adapter
from result_utils import ToolResult, post_tool_payload_fields, result_status


class HookResultStatusTests(unittest.TestCase):
    def test_explicit_error_is_preserved_by_host_adapters(self):
        for host in (
            "qoder-cli",
            "qwenwork",
            "opencode",
            "codex",
            "qwencode",
            "unknown",
            "copilot-shell",
            "claude-code",
            "cosh-ng",
        ):
            for status in ("error", "ERROR"):
                with self.subTest(
                    host=host, status=status
                ), contextlib.ExitStack() as stack:
                    adapter = load_adapter(host)
                    if host == "claude-code":
                        stack.enter_context(
                            patch.object(
                                adapter,
                                "_claude_supports_replacement",
                                return_value=False,
                            )
                        )
                        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                    if host == "cosh-ng":
                        stack.enter_context(
                            patch.dict(os.environ, {"COSH_NG_VERSION": "0.5.0"})
                        )
                    result = adapter.response(
                        {
                            "tool_name": "Bash",
                            "tool_input": {"command": "build"},
                            "tool_response": "explicit tool failure\n" * 20,
                            "status": status,
                        }
                    )
                    self.assertEqual(result.status, "error")

    def test_explicit_error_does_not_need_a_nonzero_process_code(self):
        self.assertEqual(result_status("error", False, {"exit_code": 0}), "error")

    def test_existing_inference_and_terminal_priorities_are_preserved(self):
        for status, flag, process, expected in (
            ("", False, None, "success"),
            ("success", False, {"exit_code": 0}, "success"),
            ("success", True, None, "error"),
            ("", False, {"exit_code": 1}, "error"),
            ("", False, {"exitCode": 127}, "error"),
            ("", False, {"error": "failure"}, "error"),
            ("interrupted", True, {"exit_code": 1}, "interrupted"),
            ("denied", True, {"exit_code": 1}, "denied"),
        ):
            with self.subTest(status=status, flag=flag, process=process):
                self.assertEqual(result_status(status, flag, process), expected)

    def test_failed_retrieve_is_not_advertised_as_successful_recovery(self):
        adapter = load_adapter("qoder-cli")
        marker = "0123456789abcdef01234567"
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": f"tokenless retrieve {marker}"},
            "tool_response": "recovery failed\n" * 20,
            "status": "error",
        }
        requests = []

        def core_boundary(binary, request, timeout, operation):
            requests.append(request)
            return None

        with (
            patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
            contextlib.redirect_stdout(io.StringIO()),
            patch.object(
                hook_runtime, "consume_output_optimization", return_value="none"
            ),
            patch.object(hook_runtime, "resolve_binary", return_value="isolated-core"),
            patch.object(adapter, "recovery_available", return_value=True),
            patch.object(hook_runtime, "run_compress", side_effect=core_boundary),
        ):
            hook_runtime.post_tool(adapter, "qoder-cli")
        self.assertEqual(len(requests), 1)
        operation_input = requests[0]["input"]
        self.assertEqual(operation_input["status"], "error")
        self.assertEqual(operation_input["result_kind"], "tool")
        self.assertEqual(operation_input["capabilities"]["recovery"], {"kind": "none"})
        self.assertEqual(operation_input["content"], payload["tool_response"])

    def test_result_status_ignores_benign_error_values(self):
        for benign_error in (None, False, 0, "", "   ", {}, []):
            with self.subTest(benign_error=benign_error):
                process = {"stdout": "ok", "error": benign_error, "exit_code": 0}
                self.assertEqual(result_status("", False, process), "success")
        for active_error in ("boom", True, {"message": "failed"}, ["err"]):
            with self.subTest(active_error=active_error):
                process = {"stdout": "ok", "error": active_error, "exit_code": 0}
                self.assertEqual(result_status("", False, process), "error")

    def test_post_tool_payload_fields_drops_exit_code_for_non_shell_origins(self):
        for origin in ("api_response", "file_content"):
            for key in ("exit_code", "exitCode", "returncode", "return_code"):
                with self.subTest(origin=origin, key=key):
                    envelope = {"job_id": "42", key: 137, "logs": "line\n" * 20}
                    result = ToolResult(
                        value=envelope,
                        envelope=envelope,
                        field=None,
                        origin=origin,
                        command=None,
                        status="success",
                        replace_output=True,
                        replace_with_text=False,
                        exit_code=137,
                    )
                    _, exit_code, replace_output = post_tool_payload_fields(
                        result, {key: 137}
                    )
                    self.assertIsNone(exit_code)
                    self.assertTrue(replace_output)

    def test_failed_non_shell_tool_with_payload_exit_code_does_not_enable_shell_recovery(
        self,
    ):
        for host in ("qoder-cli", "qwenwork", "opencode", "claude-code"):
            with self.subTest(host=host), contextlib.ExitStack() as stack:
                adapter = load_adapter(host)
                if host == "claude-code":
                    stack.enter_context(
                        patch.object(
                            adapter,
                            "_claude_supports_replacement",
                            return_value=True,
                        )
                    )
                payload = {
                    "tool_name": "mcp__ci__get_job",
                    "tool_input": {"job_id": "42"},
                    "tool_response": json.dumps(
                        {"job_id": "42", "exit_code": 137, "logs": "failed\n" * 40}
                    ),
                    "status": "error",
                    "exit_code": 137,
                }
                requests = []

                def core_boundary(binary, request, timeout, operation):
                    requests.append(request)
                    return None

                stdin_buf = io.StringIO(json.dumps(payload))
                stack.enter_context(patch.object(sys, "stdin", stdin_buf))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                stack.enter_context(
                    patch.object(
                        hook_runtime, "consume_output_optimization", return_value="none"
                    )
                )
                stack.enter_context(
                    patch.object(
                        hook_runtime, "resolve_binary", return_value="isolated-core"
                    )
                )
                stack.enter_context(
                    patch.object(adapter, "recovery_available", return_value=True)
                )
                stack.enter_context(
                    patch.object(hook_runtime, "run_compress", side_effect=core_boundary)
                )
                hook_runtime.post_tool(adapter, host)

                self.assertEqual(len(requests), 1)
                operation_input = requests[0]["input"]
                self.assertEqual(operation_input["content_origin"], "api_response")
                self.assertEqual(operation_input["status"], "error")
                self.assertNotIn("exit_code", operation_input)
                self.assertEqual(
                    operation_input["capabilities"]["recovery"], {"kind": "none"}
                )
                self.assertFalse(operation_input["capabilities"]["replace_output"])
                if host == "opencode":
                    self.assertIsNone(adapter.response(payload).exit_code)

    def test_claude_code_failed_grep_with_exit_code_never_enables_shell_recovery(self):
        adapter = load_adapter("claude-code")
        payload = {
            "tool_name": "Grep",
            "tool_input": {"pattern": "TODO", "output_mode": "content"},
            "tool_response": {
                "mode": "content",
                "content": "src/app.py:1: TODO\n" * 40,
                "exit_code": 2,
            },
            "status": "error",
        }
        requests = []

        def core_boundary(binary, request, timeout, operation):
            requests.append(request)
            return None

        with (
            patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            patch.object(adapter, "_claude_supports_replacement", return_value=True),
            patch.object(
                hook_runtime, "consume_output_optimization", return_value="none"
            ),
            patch.object(hook_runtime, "resolve_binary", return_value="isolated-core"),
            patch.object(adapter, "recovery_available", return_value=True),
            patch.object(hook_runtime, "run_compress", side_effect=core_boundary),
        ):
            hook_runtime.post_tool(adapter, "claude-code")
        self.assertEqual(len(requests), 1)
        operation_input = requests[0]["input"]
        self.assertEqual(operation_input["content_origin"], "api_response")
        self.assertEqual(operation_input["status"], "error")
        self.assertNotIn("exit_code", operation_input)
        self.assertEqual(
            operation_input["capabilities"]["recovery"], {"kind": "none"}
        )

    def test_shell_error_still_forwards_exit_code_and_enables_shell_recovery(self):
        adapter = load_adapter("qoder-cli")
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "pytest"},
            "tool_response": "AssertionError: boom\n" * 30,
            "status": "error",
            "exit_code": 1,
        }
        requests = []

        def core_boundary(binary, request, timeout, operation):
            requests.append(request)
            return None

        with (
            patch.object(sys, "stdin", io.StringIO(json.dumps(payload))),
            contextlib.redirect_stdout(io.StringIO()),
            patch.object(
                hook_runtime, "consume_output_optimization", return_value="none"
            ),
            patch.object(hook_runtime, "resolve_binary", return_value="isolated-core"),
            patch.object(adapter, "recovery_available", return_value=True),
            patch.object(hook_runtime, "run_compress", side_effect=core_boundary),
        ):
            hook_runtime.post_tool(adapter, "qoder-cli")
        self.assertEqual(len(requests), 1)
        operation_input = requests[0]["input"]
        self.assertEqual(operation_input["content_origin"], "command_output")
        self.assertEqual(operation_input["exit_code"], 1)
        self.assertEqual(operation_input["capabilities"]["recovery"], {"kind": "shell"})
        self.assertTrue(operation_input["capabilities"]["replace_output"])


if __name__ == "__main__":
    unittest.main()
