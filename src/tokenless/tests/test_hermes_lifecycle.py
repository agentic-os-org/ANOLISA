#!/usr/bin/env python3
"""Lifecycle contract tests for the Hermes adapter."""

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PLUGIN_SRC = os.path.join(_REPO_ROOT, "adapters", "tokenless", "hermes", "__init__.py")
_DEBUG_TOKENLESS_BIN = os.path.join(_REPO_ROOT, "target", "debug", "tokenless")


def _load_plugin(path: str, name: str):
    """Load the Hermes plugin module under a unique name."""
    sys.modules.pop("hook_utils", None)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    pre_path = sys.path[:]
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = pre_path
    return module


class HermesLifecycleTest(unittest.TestCase):
    """Pin the host-to-Core translation without duplicating Core policy."""

    @classmethod
    def setUpClass(cls):
        cls.plugin = _load_plugin(_PLUGIN_SRC, "hermes_plugin_lifecycle")

    def setUp(self):
        plugin = self.plugin
        self.requests = []
        self.response = None
        self.original_resolve = plugin._resolve_binary
        self.original_run = plugin.run_compress
        self.original_retrieve_available = plugin.tokenless_retrieve_command_available

        def resolve(name, fallback):
            del fallback
            return f"/mock/{name}"

        def run(tokenless_bin, request, timeout, operation):
            self.requests.append((tokenless_bin, request, timeout, operation))
            return self.response

        plugin._resolve_binary = resolve
        plugin.run_compress = run
        plugin.tokenless_retrieve_command_available = lambda: True

    def tearDown(self):
        self.plugin._resolve_binary = self.original_resolve
        self.plugin.run_compress = self.original_run
        self.plugin.tokenless_retrieve_command_available = self.original_retrieve_available

    def test_pre_tool_is_disabled_by_default_and_registers_only_on_opt_in(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOKENLESS_HERMES_PRETOOL_RTK", None)
            self.assertIsNone(
                self.plugin.on_pre_tool_call(
                    tool_name="terminal",
                    args={"command": "git status"},
                    session_id="session-1",
                    tool_call_id="call-1",
                )
            )
            self.assertEqual(self.requests, [])

            registered = []

            class _Ctx:
                def register_hook(self, name, fn):
                    del fn
                    registered.append(name)

            self.plugin.register(_Ctx())
            self.assertEqual(
                registered, ["on_session_start", "transform_tool_result"]
            )

        with patch.dict(os.environ, {"TOKENLESS_HERMES_PRETOOL_RTK": "1"}):
            registered_opt_in = []

            class _CtxOptIn:
                def register_hook(self, name, fn):
                    del fn
                    registered_opt_in.append(name)

            self.plugin.register(_CtxOptIn())
            self.assertEqual(
                registered_opt_in,
                ["on_session_start", "pre_tool_call", "transform_tool_result"],
            )

    @unittest.skipIf(os.name == "nt", "Hermes executable lookup uses a POSIX fixture")
    def test_cli_resolution_tracks_install_path_and_removal(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            first = os.path.join(tmp, "first")
            second = os.path.join(tmp, "second")
            os.makedirs(first)
            os.makedirs(second)
            name = "tokenless-test-cli"
            first_cli = os.path.join(first, name)
            second_cli = os.path.join(second, name)
            fallback_cli = os.path.join(home, ".local", "bin", name)

            def write_cli(path: str) -> None:
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("#!/bin/sh\n")
                os.chmod(path, 0o755)

            with patch.dict(os.environ, {"HOME": home, "PATH": first}):
                resolve = self.original_resolve
                self.assertIsNone(resolve(name, ""))
                os.makedirs(os.path.dirname(fallback_cli))
                write_cli(fallback_cli)
                self.assertEqual(resolve(name, ""), fallback_cli)
                write_cli(first_cli)
                self.assertEqual(resolve(name, ""), first_cli)
                write_cli(second_cli)
                os.environ["PATH"] = second
                self.assertEqual(resolve(name, ""), second_cli)
                os.unlink(second_cli)
                self.assertEqual(resolve(name, ""), fallback_cli)
                os.environ["PATH"] = first
                os.unlink(first_cli)
                self.assertEqual(resolve(name, ""), fallback_cli)
                os.unlink(fallback_cli)
                self.assertIsNone(resolve(name, ""))

    def test_pre_tool_blocks_with_core_rewrite(self):
        rewritten = (
            "env TOKENLESS_AGENT_ID=hermes-agent TOKENLESS_SESSION_ID=session-1 "
            "TOKENLESS_TOOL_USE_ID=call-1 TOKENLESS_DATA_DIR=/tmp/tokenless "
            "/mock/tokenless rtk git status"
        )
        self.response = {
            "arguments": {"command": rewritten},
            "action": "block_and_suggest",
            "output_optimization": "rtk",
        }

        with patch.dict(os.environ, {"TOKENLESS_HERMES_PRETOOL_RTK": "1"}):
            result = self.plugin.on_pre_tool_call(
                tool_name="terminal",
                args={"command": "git status"},
                session_id="session-1",
                tool_call_id="call-1",
            )

        self.assertEqual(
            result,
            {
                "action": "block",
                "message": f"[tokenless:rewrite] Re-execute as: {rewritten}",
            },
        )
        tokenless_bin, request, timeout, operation = self.requests[0]
        self.assertEqual(tokenless_bin, "/mock/tokenless")
        self.assertEqual(timeout, 8)
        self.assertEqual(operation, "pre_tool")
        self.assertEqual(request["protocol_version"], 2)
        self.assertEqual(request["operation"], "pre_tool")
        self.assertEqual(
            request["attribution"],
            {
                "agent_id": "hermes-agent",
                "session_id": "session-1",
                "tool_use_id": "call-1",
            },
        )
        self.assertEqual(
            request["input"],
            {
                "tool_name": "terminal",
                "arguments": {"command": "git status"},
                "command_field": "command",
                "capabilities": {
                    "replace_arguments": False,
                    "block_and_suggest": True,
                },
            },
        )

    def test_pre_tool_fail_open_paths(self):
        cases = [
            None,
            {
                "arguments": {"command": "git status"},
                "action": "passthrough",
                "output_optimization": "none",
            },
            {
                "arguments": [],
                "action": "block_and_suggest",
                "output_optimization": "rtk",
            },
            {
                "arguments": {"command": "git status"},
                "action": "block_and_suggest",
                "output_optimization": "rtk",
            },
        ]
        for response in cases:
            with self.subTest(response=response):
                self.response = response
                with patch.dict(os.environ, {"TOKENLESS_HERMES_PRETOOL_RTK": "1"}):
                    self.assertIsNone(
                        self.plugin.on_pre_tool_call(
                            tool_name="terminal", args={"command": "git status"}
                        )
                    )

        self.requests.clear()
        with patch.dict(os.environ, {"TOKENLESS_HERMES_PRETOOL_RTK": "1"}):
            self.assertIsNone(
                self.plugin.on_pre_tool_call(
                    tool_name="web_search", args={"query": "tokenless"}
                )
            )
        self.assertEqual(self.requests, [])

    def test_post_tool_applies_core_output(self):
        compact = '{"debug":true,"items":[]}'
        self.response = {
            "output": compact,
            "disposition": "applied",
            "recoverability": "lossless",
        }

        result = self.plugin.on_transform_tool_result(
            tool_name="web_search",
            args={"query": "tokenless"},
            result='{"debug": true, "items": []}',
            session_id="session-1",
            tool_call_id="call-1",
            status="ok",
        )

        self.assertEqual(result, compact)
        _, request, timeout, operation = self.requests[0]
        self.assertEqual(timeout, 8)
        self.assertEqual(operation, "post_tool")
        self.assertEqual(request["operation"], "post_tool")
        self.assertEqual(request["input"]["status"], "success")
        self.assertEqual(request["input"]["content_origin"], "api_response")
        self.assertEqual(request["input"]["output_optimization"], "none")
        self.assertEqual(
            request["input"]["capabilities"],
            {
                "replace_output": True,
                "recovery": {"kind": "shell"},
                "replace_with_text": False,
            },
        )

    def test_post_tool_disables_recovery_when_marker_command_is_unavailable(self):
        self.plugin.tokenless_retrieve_command_available = lambda: False
        self.response = {"output": "unchanged", "disposition": "passthrough"}

        self.plugin.on_transform_tool_result(
            tool_name="web_search",
            args={"query": "tokenless"},
            result='{"items":[]}',
            status="ok",
        )

        request = self.requests[0][1]["input"]
        self.assertEqual(request["capabilities"]["recovery"]["kind"], "none")

    def test_post_tool_compresses_terminal_output_field(self):
        self.response = {
            "output": "shortened <<tokenless:0123456789abcdef01234567>>",
            "disposition": "applied",
            "recoverability": "retrievable",
        }
        envelope = {
            "output": '{"results":["entry-000","entry-150"]}',
            "exit_code": 0,
            "status": "completed",
        }

        result = self.plugin.on_transform_tool_result(
            tool_name="terminal",
            args={"command": "python3 emit.py"},
            result=json.dumps(envelope),
            status="ok",
        )

        self.assertEqual(self.requests[0][1]["input"]["content"], envelope["output"])
        self.assertEqual(
            json.loads(result),
            {
                "output": "shortened <<tokenless:0123456789abcdef01234567>>",
                "exit_code": 0,
                "status": "completed",
            },
        )

    def test_post_tool_bypasses_successful_retrieve_command(self):
        self.response = {"output": "full payload", "disposition": "passthrough"}
        marker = "<<tokenless:0123456789abcdef01234567>>"

        result = self.plugin.on_transform_tool_result(
            tool_name="terminal",
            args={"command": f"tokenless retrieve '{marker}'"},
            result="full payload",
            status="ok",
        )

        self.assertIsNone(result)
        request = self.requests[0][1]["input"]
        self.assertEqual(request["result_kind"], "retrieve")
        self.assertEqual(request["capabilities"]["recovery"]["kind"], "none")

    def test_failed_terminal_preserves_error_evidence_for_core(self) -> None:
        diagnostic = "Install the missing command and retry."

        def diagnose(tokenless_bin, request, timeout, operation):
            self.requests.append((tokenless_bin, request, timeout, operation))
            return {
                "disposition": "tool_error",
                "additional_context": (
                    diagnostic if "command not found" in request["input"]["content"] else None
                ),
            }

        self.plugin.run_compress = diagnose
        for output in ("", "partial stdout\n" * 300):
            for status in ("error", ""):
                with self.subTest(output_length=len(output), status=status):
                    original = json.dumps(
                        {
                            "output": output,
                            "exit_code": -1,
                            "error": "command not found: required-command",
                        }
                    )
                    result = self.plugin.on_transform_tool_result(
                        tool_name="terminal",
                        args={"command": "required-command"},
                        result=original,
                        status=status,
                    )

                    request = self.requests[-1][1]["input"]
                    self.assertEqual(request["content"], original)
                    self.assertEqual(request["status"], "error")
                    self.assertEqual(request["capabilities"]["recovery"]["kind"], "none")
                    self.assertEqual(
                        json.loads(result),
                        {**json.loads(original), "additional_context": diagnostic},
                    )

    def test_denied_and_interrupted_terminal_keep_the_full_envelope(self) -> None:
        self.response = {"disposition": "passthrough"}
        original = json.dumps(
            {"output": "partial output", "exit_code": 130, "error": "execution stopped"}
        )
        for status in ("blocked", "interrupted"):
            with self.subTest(status=status):
                result = self.plugin.on_transform_tool_result(
                    tool_name="terminal", result=original, status=status
                )
                self.assertIsNone(result)
                self.assertEqual(self.requests[-1][1]["input"]["content"], original)

    def test_post_tool_does_not_misclassify_retrieve_like_commands(self):
        self.response = {"output": "unchanged", "disposition": "passthrough"}
        marker = "<<tokenless:0123456789abcdef01234567>>"

        for command in (
            f"tokenless retrieve '{marker}' | jq .",
            f"tokenless retrieve '{marker}' extra",
            "relative/tokenless retrieve 0123456789abcdef01234567",
        ):
            with self.subTest(command=command):
                self.requests.clear()
                self.plugin.on_transform_tool_result(
                    tool_name="terminal",
                    args={"command": command},
                    result="unchanged",
                    status="ok",
                )
                request = self.requests[0][1]["input"]
                self.assertEqual(request["result_kind"], "tool")
                self.assertEqual(request["capabilities"]["recovery"]["kind"], "shell")

        self.requests.clear()
        self.plugin.on_transform_tool_result(
            tool_name="web_search",
            args={"command": f"tokenless retrieve '{marker}'"},
            result="unchanged",
            status="ok",
        )
        request = self.requests[0][1]["input"]
        self.assertEqual(request["result_kind"], "tool")
        self.assertEqual(request["capabilities"]["recovery"]["kind"], "shell")

    def test_failed_retrieve_command_remains_a_tool_error(self):
        self.response = {"output": "missing", "disposition": "passthrough"}
        marker = "<<tokenless:0123456789abcdef01234567>>"

        self.plugin.on_transform_tool_result(
            tool_name="terminal",
            args={"command": f"tokenless retrieve '{marker}'"},
            result="stash entry not found",
            status="error",
        )

        request = self.requests[0][1]["input"]
        self.assertEqual(request["status"], "error")
        self.assertEqual(request["result_kind"], "tool")
        self.assertEqual(request["capabilities"]["recovery"]["kind"], "none")

    def test_post_tool_maps_host_status_and_content_origin(self):
        self.response = {"output": "unchanged", "disposition": "passthrough"}
        cases = [
            ("read_file", "ok", "file_content", "success"),
            ("terminal", "error", "command_output", "error"),
            ("web_search", "blocked", "api_response", "denied"),
            ("web_search", "interrupted", "api_response", "interrupted"),
        ]

        for tool_name, status, origin, expected_status in cases:
            with self.subTest(tool_name=tool_name, status=status):
                self.requests.clear()
                result = self.plugin.on_transform_tool_result(
                    tool_name=tool_name,
                    args={},
                    result="unchanged",
                    status=status,
                )
                self.assertIsNone(result)
                request = self.requests[0][1]
                self.assertEqual(request["input"]["content_origin"], origin)
                self.assertEqual(request["input"]["status"], expected_status)

    def test_post_tool_passes_shell_commands_for_file_read_classification(self):
        self.response = {"output": "unchanged", "disposition": "passthrough"}
        for tool_name, args, expected in (
            ("terminal", {"command": "cat page.html"}, "cat page.html"),
            ("terminal", {"command": 7}, None),
            ("web_search", {"command": "cat page.html"}, None),
        ):
            with self.subTest(tool_name=tool_name, args=args):
                self.requests.clear()
                self.plugin.on_transform_tool_result(
                    tool_name=tool_name,
                    args=args,
                    result="unchanged",
                    status="ok",
                )
                request = self.requests[0][1]
                self.assertEqual(request["input"].get("command"), expected)

    def test_post_tool_infers_status_when_host_omits_it(self):
        self.response = {"output": "unchanged", "disposition": "passthrough"}

        for result, expected_status in (
            ('{"items":[]}', "success"),
            ('{"error":"missing command"}', "error"),
            ("plain output", "success"),
        ):
            with self.subTest(result=result):
                self.requests.clear()
                self.assertIsNone(
                    self.plugin.on_transform_tool_result(
                        tool_name="web_search",
                        args={},
                        result=result,
                    )
                )
                request = self.requests[0][1]
                self.assertEqual(request["input"]["status"], expected_status)

    def test_post_tool_marks_only_attributed_rtk_wrapper(self):
        self.response = {"output": "unchanged", "disposition": "passthrough"}
        attributed = (
            "env TOKENLESS_AGENT_ID=hermes-agent TOKENLESS_SESSION_ID=session-1 "
            "TOKENLESS_TOOL_USE_ID=call-1 TOKENLESS_DATA_DIR=/tmp/tokenless "
            "/usr/bin/tokenless rtk git status"
        )

        self.plugin.on_transform_tool_result(
            tool_name="terminal",
            args={"command": attributed},
            result="rtk output",
            status="ok",
        )
        self.assertEqual(self.requests[-1][1]["input"]["output_optimization"], "rtk")
        self.assertEqual(self.requests[-1][1]["input"]["capabilities"]["recovery"]["kind"], "none")

        self.plugin.on_transform_tool_result(
            tool_name="terminal",
            args={"command": f"echo $({attributed})"},
            result="nested rtk output",
            status="ok",
        )
        self.assertEqual(self.requests[-1][1]["input"]["output_optimization"], "rtk")

        for manual in (
            "/mock/tokenless rtk git status",
            # A standalone RTK under the attributed environment is not the wrapper.
            attributed.replace("/usr/bin/tokenless rtk", "/usr/local/bin/rtk"),
            # Neither is another tokenless subcommand.
            attributed.replace(" rtk git status", " stats"),
        ):
            with self.subTest(command=manual):
                self.plugin.on_transform_tool_result(
                    tool_name="terminal",
                    args={"command": manual},
                    result="manual rtk output",
                    status="ok",
                )
                self.assertEqual(
                    self.requests[-1][1]["input"]["output_optimization"], "none"
                )

        self.plugin.on_transform_tool_result(
            tool_name="terminal",
            args={
                "command": (
                    "env TOKENLESS_AGENT_ID=hermes-agent "
                    "TOKENLESS_DATA_DIR=/tmp/tokenless /mock/tokenless rtk git status"
                )
            },
            result="partial wrapper output",
            status="ok",
        )
        self.assertEqual(self.requests[-1][1]["input"]["output_optimization"], "none")

    def test_post_tool_appends_core_error_context(self):
        self.response = {
            "output": "command not found",
            "disposition": "tool_error",
            "additional_context": "Install the missing command and retry.",
        }

        result = self.plugin.on_transform_tool_result(
            tool_name="terminal",
            args={"command": "missing-command"},
            result="command not found",
            status="error",
        )

        self.assertEqual(
            result,
            "command not found\n\nInstall the missing command and retry.",
        )

    def test_post_tool_fail_open_paths(self):
        for response in (
            None,
            {"output": 42, "disposition": "applied"},
            {"output": "unchanged", "disposition": "recoverability_unavailable"},
            {"output": "unchanged", "disposition": "no_savings"},
        ):
            with self.subTest(response=response):
                self.response = response
                self.assertIsNone(
                    self.plugin.on_transform_tool_result(
                        tool_name="web_search",
                        args={},
                        result="unchanged",
                        status="ok",
                    )
                )

        self.requests.clear()
        self.assertIsNone(
            self.plugin.on_transform_tool_result(
                tool_name="web_search",
                args={},
                result="unchanged",
                status="future_status",
            )
        )
        self.assertEqual(self.requests, [])

    def test_post_tool_compresses_failing_terminal_output_when_error_field_absent(self):
        self.response = {
            "output": "compressed failing log",
            "disposition": "applied",
            "recoverability": "retrievable",
        }
        original = json.dumps(
            {
                "output": "Compiling pkg v0.1.0\n" * 40 + "error[E0308]: mismatched types\n",
                "exit_code": 101,
                "stderr": "command not found",
                "error": None,
            }
        )
        self.assertEqual(self.plugin._protocol_status("", original), "error")
        result = self.plugin.on_transform_tool_result(
            tool_name="terminal",
            args={"command": "cargo test", "workdir": "/repo"},
            result=original,
            status="error",
            session_id="session-1",
            tool_call_id="call-2",
        )
        decoded = json.loads(result)
        self.assertEqual(decoded["output"], "compressed failing log")
        req = self.requests[-1][1]["input"]
        self.assertEqual(req["status"], "error")
        self.assertEqual(req["exit_code"], 101)
        self.assertNotIn("stderr", req)
        self.assertNotIn("cwd", req)
        self.assertNotIn("original_command", req)
        self.assertEqual(req["capabilities"]["replace_output"], True)
        self.assertEqual(req["capabilities"]["recovery"], {"kind": "shell"})

    def test_post_tool_reads_only_integer_hermes_exit_code(self):
        self.response = {
            "output": "compressed failing log",
            "disposition": "applied",
            "recoverability": "retrievable",
        }
        for payload, expected_status, expected_exit in (
            ({"output": "log\n", "exit_code": 2}, "error", 2),
            ({"output": "log\n", "exit_code": 0}, "success", 0),
            ({"output": "log\n", "exit_code": True}, "success", None),
            ({"output": "log\n", "exit_code": None, "exitCode": 2}, "success", None),
            ({"output": "log\n", "returncode": 3}, "success", None),
            ({"output": "log\n", "process": {"exit_code": 7}}, "success", None),
        ):
            with self.subTest(payload=payload):
                self.requests.clear()
                encoded = json.dumps(payload)
                self.assertEqual(self.plugin._protocol_status("", encoded), expected_status)
                self.plugin.on_transform_tool_result(
                    tool_name="terminal",
                    args={"command": "cargo test"},
                    result=encoded,
                    status="",
                    session_id="session-1",
                    tool_call_id="call-4",
                )
                req = self.requests[-1][1]["input"]
                self.assertEqual(req["status"], expected_status)
                self.assertEqual(req.get("exit_code"), expected_exit)

    def test_post_tool_ignores_exit_code_for_non_shell_tools_when_status_omitted(self):
        self.response = {
            "output": '{"exit_code":1,"items":[{"id":1}]}',
            "disposition": "applied",
            "recoverability": "lossless",
        }
        payload = json.dumps({"exit_code": 1, "items": [{"id": 1}]})
        self.assertEqual(
            self.plugin._protocol_status("", payload, is_shell=False), "success"
        )
        result = self.plugin.on_transform_tool_result(
            tool_name="web_search",
            args={"query": "ci jobs"},
            result=payload,
            status="",
            session_id="session-1",
            tool_call_id="call-non-shell",
        )
        self.assertEqual(result, '{"exit_code":1,"items":[{"id":1}]}')
        req = self.requests[-1][1]["input"]
        self.assertEqual(req["status"], "success")
        self.assertNotIn("exit_code", req)

        error_payload = json.dumps({"error": "rate limited", "items": []})
        self.assertEqual(
            self.plugin._protocol_status("", error_payload, is_shell=False), "error"
        )

    def _transform(self, tool_name, result, status="ok"):
        """Run one PostTool call and return its result and Core input."""
        transformed = self.plugin.on_transform_tool_result(
            tool_name=tool_name, args={}, result=result, status=status
        )
        return transformed, self.requests[-1][1]["input"]

    def test_terminal_exit_code_overrides_only_a_success_status(self):
        # Hermes 0.19.0 reports "ok" whenever the envelope has no error text.
        self.response = {"disposition": "passthrough"}
        for status, exit_code, expected in (
            ("ok", 1, "error"),
            ("OK", 124, "error"),
            ("success", -1, "error"),
            ("ok", 0, "success"),
            ("ok", None, "success"),
            ("ok", True, "success"),
            ("ok", "1", "success"),
            ("error", 0, "error"),
            ("blocked", 1, "denied"),
            ("denied", 1, "denied"),
            ("interrupted", 130, "interrupted"),
        ):
            with self.subTest(status=status, exit_code=exit_code):
                envelope = {"output": "log\n", "exit_code": exit_code, "error": None}
                _, request = self._transform("terminal", json.dumps(envelope), status)
                self.assertEqual(request["status"], expected)

        _, request = self._transform("terminal", "plain output")
        self.assertEqual(request["status"], "success")
        self.requests.clear()
        self.assertIsNone(
            self.plugin.on_transform_tool_result(
                tool_name="terminal", result='{"exit_code": 1}', status="future_status"
            )
        )
        self.assertEqual(self.requests, [])

    def test_exit_code_of_other_tools_keeps_the_host_success(self):
        self.response = {"disposition": "passthrough"}
        for tool_name, payload in (
            ("process", {"status": "already_exited", "exit_code": 1, "output": "log"}),
            ("process", {"status": "exited", "exit_code": -15}),
            ("execute_code", {"exit_code": 1, "output": "log"}),
            ("web_search", {"exit_code": 1}),
        ):
            with self.subTest(tool_name=tool_name, payload=payload):
                _, request = self._transform(tool_name, json.dumps(payload))
                self.assertEqual(request["status"], "success")

    def test_failed_retrieve_reported_as_ok_is_not_a_retrieve_result(self):
        self.response = {"disposition": "passthrough"}
        self.plugin.on_transform_tool_result(
            tool_name="terminal",
            args={"command": "tokenless retrieve 0123456789abcdef01234567"},
            result=json.dumps({"output": "not found", "exit_code": 1, "error": None}),
            status="ok",
        )
        request = self.requests[-1][1]["input"]
        self.assertEqual(request["status"], "error")
        self.assertEqual(request["result_kind"], "tool")
        self.assertEqual(request["capabilities"]["recovery"]["kind"], "none")

    def test_json_results_are_replaced_only_by_equivalent_json(self):
        original = '{"bytes_written": 5, "resolved_path": "/tmp/a", "error": null}'
        compact = '{"bytes_written":5,"resolved_path":"/tmp/a","error":null}'
        for tool_name, result, output, expected in (
            ("write_file", original, compact, compact),
            ("write_file", original, "bytes_written: 5", None),
            ("write_file", original, '{"resolved_path":"/tmp/a"}', None),
            ("write_file", original, "[5]", None),
            ("process", '{"status": "exited"}', "status: exited", None),
            ("web_search", '[{"id": 1}]', '[{"id":1}]', '[{"id":1}]'),
            ("web_search", '[{"id": 1}]', '{"id":1}', None),
        ):
            with self.subTest(tool_name=tool_name, output=output):
                self.response = {"disposition": "applied", "output": output}
                transformed, request = self._transform(tool_name, result)
                self.assertEqual(transformed, expected)
                self.assertTrue(request["capabilities"]["replace_output"])
                self.assertFalse(request["capabilities"]["replace_with_text"])

    def test_todo_results_only_accept_lossless_json(self):
        original = '{"todos": [{"id": "1"}, {"id": "2"}], "summary": {"total": 2}}'
        compact = '{"todos":[{"id":"1"},{"id":"2"}],"summary":{"total":2}}'
        sampled = '{"todos":[{"id":"1"},"1 of 2 records omitted."],"summary":{"total":2}}'
        for output, expected in ((compact, compact), (sampled, None)):
            with self.subTest(output=output):
                self.response = {"disposition": "applied", "output": output}
                transformed, request = self._transform("todo", original)
                self.assertEqual(transformed, expected)
                self.assertEqual(request["capabilities"]["recovery"], {"kind": "none"})
                # The same sampling stays available to tools Hermes does not replay.
                self.assertEqual(self._transform("web_search", original)[0], output)

    def test_text_results_still_accept_text(self):
        self.response = {"disposition": "applied", "output": "short"}
        for tool_name, result in (
            ("web_search", "a long plain result"),
            ("web_search", '"a JSON string"'),
            ("terminal", "plain output"),
            ("web_search", '{"truncated": '),
            ("web_search", "[" * 100_000),
        ):
            with self.subTest(tool_name=tool_name, result=result[:20]):
                transformed, request = self._transform(tool_name, result)
                self.assertEqual(transformed, "short")
                self.assertTrue(request["capabilities"]["replace_with_text"])

        envelope = {"output": '{"id": 1}', "exit_code": 0, "error": None}
        transformed, request = self._transform("terminal", json.dumps(envelope))
        self.assertEqual(json.loads(transformed), {**envelope, "output": "short"})
        self.assertTrue(request["capabilities"]["replace_with_text"])

    def test_error_context_keeps_json_results_parseable(self):
        context = '安装 "ripgrep" first.\nThen retry.'
        self.response = {"disposition": "tool_error", "additional_context": context}
        for tool_name, status, result in (
            ("terminal", "ok", '{"output": "x", "exit_code": 1, "error": null}'),
            ("terminal", "ok", '{"output": "x", "exit_code": 124, "error": null}\n'),
            ("write_file", "error", '{"error": "denied", "big": 12345678901234567890.10}'),
            ("web_search", "error", '{ "error": "\\ud800" }'),
            ("web_search", "error", "{}"),
        ):
            with self.subTest(tool_name=tool_name, result=result):
                transformed, _ = self._transform(tool_name, result, status)
                self.assertEqual(
                    json.loads(transformed),
                    {**json.loads(result), "additional_context": context},
                )
                # Every byte before the closing brace is the host's own text.
                self.assertTrue(transformed.startswith(result.rstrip()[:-1].rstrip()))

        for result in ('[{"error": "x"}]', '"failed"', '{"error":"x","additional_context":"host"}'):
            with self.subTest(result=result):
                self.assertIsNone(self._transform("web_search", result, "error")[0])
        self.assertEqual(
            self._transform("web_search", "Error: x", "error")[0], f"Error: x\n\n{context}"
        )

    def test_blank_replacement_keeps_the_original_result(self):
        for output in ("", " \n\t"):
            self.response = {"disposition": "applied", "output": output}
            for tool_name, result in (
                ("terminal", '{"output": "log", "exit_code": 0, "error": null}'),
                ("terminal", '{"output": "log", "exit_code": 1, "error": null}'),
                ("terminal", "plain output"),
                ("web_search", "plain output"),
                ("web_search", '{"items": []}'),
            ):
                with self.subTest(output=output, result=result):
                    self.assertIsNone(self._transform(tool_name, result)[0])


@unittest.skipUnless(os.path.exists(_DEBUG_TOKENLESS_BIN), "tokenless debug binary not built")
class HermesRealBinaryTest(unittest.TestCase):
    """Exercise Hermes PostTool failure compression against the real Core binary."""

    @classmethod
    def setUpClass(cls):
        cls.plugin = _load_plugin(_PLUGIN_SRC, "hermes_plugin_real_binary")

    def test_failing_build_log_compresses_and_restores_exact_original(self):
        cargo_error = (
            "$ cargo build\n"
            + "".join(
                f"   Compiling package-{idx:03} v0.1.{idx} (/workspace/crates/pkg-{idx:03})\n"
                for idx in range(30)
            )
            + "error[E0308]: mismatched types\n"
            + "error: could not compile `pkg-029` (lib) due to 1 previous error\n"
        )
        with tempfile.TemporaryDirectory(prefix="tokenless-hermes-real-") as tmp:
            bin_dir = os.path.join(tmp, "bin")
            data_dir = os.path.join(tmp, "state")
            os.makedirs(bin_dir)
            os.symlink(_DEBUG_TOKENLESS_BIN, os.path.join(bin_dir, "tokenless"))
            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "TOKENLESS_DATA_DIR": data_dir,
                "TOKENLESS_COMPRESSION_ENABLED": "1",
                "TOKENLESS_EXCLUDE_COMMANDS": "[]",
                "TOKENLESS_STATS_ENABLED": "0",
                "TOKENLESS_SLS_ENABLED": "0",
            }
            original_envelope = {
                "output": cargo_error,
                "exit_code": 1,
                "error": None,
            }
            with (
                patch.dict(os.environ, env, clear=False),
                patch.object(
                    self.plugin,
                    "_resolve_binary",
                    side_effect=lambda name, fallback: (
                        _DEBUG_TOKENLESS_BIN if name == "tokenless" else None
                    ),
                ),
            ):
                os.environ.pop("TOKENLESS_STASH_DB", None)
                os.environ.pop("TOKENLESS_STATS_DB", None)
                transformed = self.plugin.on_transform_tool_result(
                    tool_name="terminal",
                    args={"command": "cargo build"},
                    result=json.dumps(original_envelope),
                    status="",
                    session_id="hermes-real-session",
                    tool_call_id="hermes-real-call-1",
                )
                self.assertIsNotNone(transformed)
                decoded = json.loads(transformed)
                self.assertEqual(decoded["exit_code"], 1)
                self.assertIsNone(decoded["error"])
                compressed = decoded["output"]
                self.assertLess(len(compressed), len(cargo_error))
                self.assertIn("error[E0308]: mismatched types", compressed)
                self.assertIn("could not compile", compressed)
                self.assertNotIn("[tokenless:env]", compressed)
                match = re.search(r"tokenless retrieve ([0-9a-f]{24})", compressed)
                self.assertIsNotNone(match, compressed)
                recovered = subprocess.run(
                    [_DEBUG_TOKENLESS_BIN, "retrieve", match.group(1)],
                    capture_output=True,
                    text=True,
                    check=True,
                    env={**os.environ, **env},
                )
                self.assertIn("Compiling package-010", recovered.stdout)
                reconstructed = re.sub(
                    r"^\d+ compilation progress lines omitted\.[^\n]*\n",
                    lambda _: recovered.stdout,
                    compressed,
                    count=1,
                    flags=re.MULTILINE,
                )
                self.assertEqual(reconstructed, cargo_error)

                # Reuse the same compressible cargo log with exit_code 127 so the
                # assertion specifically verifies the hard-exit passthrough guard.
                hard_failure = json.dumps(
                    {
                        "output": cargo_error,
                        "exit_code": 127,
                        "error": None,
                    }
                )
                # Hermes labels this envelope "ok" because `error` is empty.
                for status in ("error", "ok"):
                    self.assertIsNone(
                        self.plugin.on_transform_tool_result(
                            tool_name="terminal",
                            args={"command": "cargo build"},
                            result=hard_failure,
                            status=status,
                            session_id="hermes-real-session",
                            tool_call_id="hermes-real-call-2",
                        )
                    )

    def test_json_tool_results_stay_json_and_todos_stay_complete(self):
        # 60 records are enough for Core to prefer TOON or to sample the list.
        todos = [{"id": str(idx), "content": f"task {idx}", "status": "open"} for idx in range(60)]
        original = {"todos": todos, "summary": {"total": 60}}
        with tempfile.TemporaryDirectory(prefix="tokenless-hermes-real-") as tmp:
            env = {
                "TOKENLESS_DATA_DIR": tmp,
                "TOKENLESS_COMPRESSION_ENABLED": "1",
                "TOKENLESS_STATS_ENABLED": "0",
                "TOKENLESS_SLS_ENABLED": "0",
            }
            with (
                patch.dict(os.environ, env, clear=False),
                patch.object(self.plugin, "_resolve_binary", return_value=_DEBUG_TOKENLESS_BIN),
            ):
                transformed = self.plugin.on_transform_tool_result(
                    tool_name="todo", args={}, result=json.dumps(original), status="ok"
                )
        self.assertIsNotNone(transformed)
        self.assertEqual(json.loads(transformed), original)


if __name__ == "__main__":
    unittest.main(verbosity=2)
