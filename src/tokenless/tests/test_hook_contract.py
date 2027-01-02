#!/usr/bin/env python3
"""Adapter contract suite for the common hooks (roadmap §5.6).

Every migrated adapter must behave correctly for the five behavior
classes — passthrough, replacement, no-savings, timeout, and malformed
input (both malformed hook stdin and malformed core stdout) — and must
start at most one Tokenless subprocess per invocation. The core is the
mock protocol binary in tests/contract/mock_tokenless.py, so this suite
tests the adapters' envelope translation, not compression itself.

Later adapter migrations extend the agent matrices below rather than
adding new suites.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "contract"))

import contract_runner
import corpus

if corpus.HOOKS_DIR not in sys.path:
    sys.path.insert(1, corpus.HOOKS_DIR)

import hook_utils

# Behavior classes whose envelope must be a plain skip on every replacement
# host: the hook fails open and emits the original unchanged.
FAIL_OPEN_BEHAVIORS = [
    "no_savings",
    "passthrough",
    "error_disposition",
    "nonzero_exit",
    "malformed_stdout",
]

PRE_TOOL_AGENTS = {
    "claude-code": {"TOKENLESS_AGENT_ID": "claude-code"},
    "qoder-cli": {"TOKENLESS_AGENT_ID": "qoder-cli"},
    "qwenwork": {"TOKENLESS_AGENT_ID": "qwenwork"},
    "opencode": {"TOKENLESS_AGENT_ID": "opencode"},
    "qwencode": {"TOKENLESS_AGENT_ID": "qwencode"},
    "cosh-ng": {"COSH_NG_VERSION": "0.5.0"},
}
RESPONSE_AGENTS = {
    **corpus.RESPONSE_AGENTS,
    "qwenwork": {"TOKENLESS_AGENT_ID": "qwenwork"},
}


# Nesting depth derived from the recursion limit (matching
# test_hook_utils_categories.py) so deep-nesting contract cases trip
# json.load across CPython versions.
DEEP_NESTING_DEPTH = sys.getrecursionlimit() * 50


def _deep_json_object(field: str, depth: int = DEEP_NESTING_DEPTH) -> str:
    return '{"' + field + '":' + ("[" * depth) + "0" + ("]" * depth) + "}"


def load_fixture(kind: str, name: str) -> str:
    with open(corpus.fixture_path(kind, name)) as f:
        return f.read()


def mock_applied_output(content: str) -> str:
    """The deterministic transform mock_tokenless.py applies."""
    data = json.loads(content)
    if isinstance(data, str):
        data = json.loads(data)

    def truncate(value):
        if isinstance(value, str):
            return value[:20] if len(value) > 20 else value
        if isinstance(value, list):
            return [truncate(item) for item in value]
        if isinstance(value, dict):
            return {key: truncate(item) for key, item in value.items()}
        return value

    return json.dumps(truncate(data), separators=(",", ":"), ensure_ascii=False)


class PreToolHookContract(unittest.TestCase):
    def run_case(self, agent: str, behavior: str | None):
        payload = json.dumps(
            {
                "session_id": "session-1",
                "tool_use_id": "call-1",
                "tool_call_id": "call-1",
                "tool_name": "Bash",
                "tool_input": {"command": "grep error log"},
            }
        )
        return contract_runner.run_case(
            corpus.PRE_TOOL_HOOK,
            payload,
            PRE_TOOL_AGENTS[agent],
            behavior,
        )

    def test_replacement(self):
        expected = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "tool_input": {"command": "/mock/rtk grep error log"},
                "updatedInput": {"command": "/mock/rtk grep error log"},
            }
        }
        for agent in PRE_TOOL_AGENTS:
            with self.subTest(agent=agent):
                result = self.run_case(agent, "applied")
                self.assertEqual(result.envelope, expected)
                self.assertEqual(result.spawns, [corpus.PRE_TOOL_COMMAND])
                self.assertEqual(result.requests[0]["operation"], "pre_tool")

    def test_fail_open_classes_pass_through(self):
        for agent in PRE_TOOL_AGENTS:
            for behavior in FAIL_OPEN_BEHAVIORS:
                with self.subTest(agent=agent, behavior=behavior):
                    result = self.run_case(agent, behavior)
                    self.assertEqual(result.envelope, {})
                    self.assertEqual(result.spawns, [corpus.PRE_TOOL_COMMAND])

    def test_missing_binary_passes_through_without_spawning(self):
        for agent in PRE_TOOL_AGENTS:
            with self.subTest(agent=agent):
                result = self.run_case(agent, None)
                self.assertEqual(result.envelope, {})
                self.assertEqual(result.spawns, [])

    def test_malformed_and_deep_json_stdin_pass_through(self):
        cases = [
            ("malformed-stdin", "this is not JSON {{"),
            ("deep-json-stdin", _deep_json_object("tool_input")),
        ]
        for agent in PRE_TOOL_AGENTS:
            for case_name, stdin_text in cases:
                with self.subTest(agent=agent, case=case_name):
                    result = contract_runner.run_case(
                        corpus.PRE_TOOL_HOOK,
                        stdin_text,
                        PRE_TOOL_AGENTS[agent],
                        "applied",
                    )
                    self.assertEqual(result.proc.returncode, 0, result.proc.stderr)
                    self.assertEqual(result.envelope, {})
                    self.assertEqual(result.spawns, [])
                    self.assertIn(
                        "failed to read PreToolUse payload. Passing through unchanged.",
                        result.proc.stderr,
                    )


class ResponseHookContract(unittest.TestCase):
    maxDiff = None

    # Replacement hosts and how an applied output lands in their envelope.
    # qwencode is additionalContext-only: Core sees that it cannot replace
    # output and returns passthrough, but the hook still makes its one v2 call.
    REPLACEMENT_AGENTS = ["claude-code", "qoder-cli", "qwenwork", "opencode", "cosh-ng"]

    def setUp(self):
        self.fixture = load_fixture("post_tool", "api_records")
        payload = json.loads(self.fixture)
        self.content = json.dumps(
            payload["tool_response"], separators=(",", ":"), ensure_ascii=False
        )

    def run_case(
        self,
        agent: str,
        behavior,
        *,
        tokenless_on_path: bool = True,
        extra_env: dict[str, str] | None = None,
    ):
        return contract_runner.run_case(
            corpus.RESPONSE_HOOK,
            self.fixture,
            RESPONSE_AGENTS[agent],
            behavior,
            tokenless_on_path=tokenless_on_path,
            extra_env=extra_env,
        )

    def expected_replacement(self, agent: str) -> dict:
        output_text = mock_applied_output(self.content)
        if agent == "cosh-ng":
            value_key, value = "updatedToolResponse", output_text
        elif agent == "qoder-cli":
            value_key, value = "updatedToolOutput", output_text
        else:
            value_key, value = "updatedToolOutput", json.loads(output_text)
        envelope: dict = {
            "hookSpecificOutput": {"hookEventName": "PostToolUse", value_key: value},
        }
        if agent not in {"qoder-cli", "qwenwork"}:
            envelope["suppressOutput"] = True
        return envelope

    def test_replacement(self):
        for agent in self.REPLACEMENT_AGENTS:
            with self.subTest(agent=agent):
                result = self.run_case(agent, "applied")
                self.assertEqual(result.envelope, self.expected_replacement(agent))
                self.assertEqual(result.spawns, ["compress"])
                self.assertEqual(
                    result.requests[0]["input"]["capabilities"]["recovery"]["kind"], "shell"
                )

    def test_retrieve_command_is_bypassed(self):
        marker = "<<tokenless:0123456789abcdef01234567>>"
        payload = json.loads(self.fixture)
        payload.update(
            {
                "tool_name": "Bash",
                "tool_input": {"command": f"tokenless retrieve '{marker}'"},
            }
        )
        for agent in self.REPLACEMENT_AGENTS:
            with self.subTest(agent=agent):
                agent_payload = dict(payload)
                if agent == "qwenwork":
                    # QwenWork skips streamless shell dicts before spawning Core.
                    agent_payload["tool_response"] = {"stdout": self.content, "stderr": ""}
                result = contract_runner.run_case(
                    corpus.RESPONSE_HOOK,
                    json.dumps(agent_payload),
                    RESPONSE_AGENTS[agent],
                    "applied",
                )
                self.assertEqual(result.envelope, {})
                self.assertEqual(result.spawns, ["compress"])
                request = result.requests[0]["input"]
                self.assertEqual(request["result_kind"], "retrieve")
                self.assertEqual(request["capabilities"]["recovery"]["kind"], "none")

    def test_fallback_binary_does_not_advertise_marker_recovery(self):
        result = self.run_case(
            "claude-code",
            "applied",
            tokenless_on_path=False,
        )

        self.assertEqual(result.spawns, ["compress"])
        self.assertEqual(result.requests[0]["input"]["capabilities"]["recovery"]["kind"], "none")

    def test_failed_retrieve_command_remains_a_tool_error(self):
        marker = "<<tokenless:0123456789abcdef01234567>>"
        payload = json.loads(self.fixture)
        payload.update(
            {
                "tool_name": "Bash",
                "tool_input": {"command": f"tokenless retrieve '{marker}'"},
                "is_error": True,
            }
        )
        result = contract_runner.run_case(
            corpus.RESPONSE_HOOK,
            json.dumps(payload),
            RESPONSE_AGENTS["claude-code"],
            "passthrough",
        )
        request = result.requests[0]["input"]
        self.assertEqual(request["status"], "error")
        self.assertEqual(request["result_kind"], "tool")
        self.assertEqual(request["capabilities"]["recovery"]["kind"], "none")

    def test_fail_open_classes_pass_through(self):
        for agent in self.REPLACEMENT_AGENTS:
            for behavior in FAIL_OPEN_BEHAVIORS:
                with self.subTest(agent=agent, behavior=behavior):
                    result = self.run_case(agent, behavior)
                    self.assertEqual(result.envelope, {})
                    self.assertEqual(result.spawns, ["compress"])

    def test_additive_host_declares_passthrough_capability(self):
        for behavior in ["applied"] + FAIL_OPEN_BEHAVIORS:
            with self.subTest(behavior=behavior):
                result = self.run_case("qwencode", behavior)
                self.assertEqual(result.envelope, {})
                self.assertEqual(result.spawns, ["compress"])
                if result.requests:
                    self.assertEqual(
                        result.requests[0]["input"]["capabilities"]["recovery"], {"kind": "none"}
                    )

    def test_missing_binary_passes_through(self):
        for agent in self.REPLACEMENT_AGENTS:
            with self.subTest(agent=agent):
                result = self.run_case(agent, None)
                self.assertEqual(result.envelope, {})
                self.assertEqual(result.spawns, [])

    def test_malformed_hook_stdin_passes_through(self):
        cases = [
            ("malformed-stdin", "this is not JSON {{"),
            ("deep-json-stdin", _deep_json_object("tool_response")),
        ]
        for agent in self.REPLACEMENT_AGENTS + ["qwencode"]:
            for case_name, stdin_text in cases:
                with self.subTest(agent=agent, case=case_name):
                    result = contract_runner.run_case(
                        corpus.RESPONSE_HOOK,
                        stdin_text,
                        RESPONSE_AGENTS[agent],
                        "applied",
                    )
                    self.assertEqual(result.proc.returncode, 0, result.proc.stderr)
                    self.assertEqual(result.envelope, {})
                    self.assertEqual(result.spawns, [])
                    self.assertIn(
                        "failed to read PostToolUse payload. Passing through unchanged.",
                        result.proc.stderr,
                    )

    def test_qwenwork_preserves_mcp_response_types(self):
        records = [{"name": "row", "details": "x" * 500}]
        for response in (records, {"records": records}, json.dumps(records)):
            with self.subTest(response_type=type(response).__name__):
                payload = json.loads(self.fixture)
                payload.update(tool_name="mcp__office__list_rows", tool_response=response)
                result = contract_runner.run_case(
                    corpus.RESPONSE_HOOK,
                    json.dumps(payload),
                    RESPONSE_AGENTS["qwenwork"],
                    "applied",
                )
                hso = result.envelope["hookSpecificOutput"]
                replacement = hso["updatedToolOutput"]
                self.assertIsInstance(replacement, type(response))
                expected = mock_applied_output(json.dumps(response))
                self.assertEqual(
                    replacement, expected if isinstance(response, str) else json.loads(expected)
                )
                self.assertNotIn("additionalContext", hso)
                self.assertEqual(result.spawns, ["compress"])
                request = result.requests[0]
                self.assertEqual(request["attribution"]["agent_id"], "qwenwork")
                self.assertEqual(request["input"]["content_origin"], "api_response")
                self.assertTrue(request["input"]["capabilities"]["replace_output"])

    def test_qwenwork_preserves_file_content(self):
        for tool in ("Read", "Glob", "Grep", "Write", "Edit"):
            with self.subTest(tool=tool):
                payload = json.loads(self.fixture)
                payload.update(tool_name=tool, tool_input={})
                result = contract_runner.run_case(
                    corpus.RESPONSE_HOOK,
                    json.dumps(payload),
                    RESPONSE_AGENTS["qwenwork"],
                    "applied",
                )
                self.assertEqual(result.envelope, {})
                if result.requests:
                    self.assertEqual(result.requests[0]["input"]["content_origin"], "file_content")

    def test_qwenwork_skips_streamless_managed_shell_without_spawning(self):
        payload = {
            "session_id": "session-1",
            "tool_use_id": "call-1",
            "tool_name": "Bash",
            "tool_input": {"command": "echo hi"},
            "tool_response": {"kind": "completed", "exitCode": 0},
        }
        result = contract_runner.run_case(
            corpus.RESPONSE_HOOK,
            json.dumps(payload),
            RESPONSE_AGENTS["qwenwork"],
            "applied",
        )
        self.assertEqual(result.envelope, {})
        self.assertEqual(result.spawns, [])

    def test_timeout_kills_the_subprocess_and_passes_through(self):
        for agent in ("claude-code", "qwenwork"):
            with self.subTest(agent=agent):
                result = self.run_case(
                    agent,
                    "timeout",
                    extra_env={"TOKENLESS_HOOK_TIMEOUT_SECS": "0.5"},
                )
                self.assertEqual(result.envelope, {})
                self.assertEqual(result.spawns, ["compress"])


class SchemaHookContract(unittest.TestCase):
    maxDiff = None

    AGENTS = ["qwencode", "cosh-ng"]

    def setUp(self):
        self.fixture = load_fixture("before_model", "tools_canonical")
        payload = json.loads(self.fixture)
        self.tools = payload["llm_request"]["config"]["tools"]
        self.content = json.dumps(self.tools, separators=(",", ":"))

    def run_case(
        self,
        agent: str,
        behavior,
        *,
        extra_env: dict[str, str] | None = None,
    ):
        return contract_runner.run_case(
            corpus.SCHEMA_HOOK,
            self.fixture,
            corpus.SCHEMA_AGENTS[agent],
            behavior,
            extra_env=extra_env,
        )

    def envelope_with(self, tools) -> dict:
        return {
            "hookSpecificOutput": {
                "hookEventName": "BeforeModel",
                "llm_request": {"config": {"tools": tools}},
            }
        }

    def test_replacement(self):
        expected = self.envelope_with(json.loads(mock_applied_output(self.content)))
        for agent in self.AGENTS:
            with self.subTest(agent=agent):
                result = self.run_case(agent, "applied")
                self.assertEqual(result.envelope, expected)
                self.assertEqual(result.spawns, ["compress"])
                self.assertEqual(
                    result.requests[0]["input"]["capabilities"]["recovery"]["kind"], "none"
                )

    def test_no_savings_wraps_the_original(self):
        # The historical schema-hook behavior: a well-formed response whose
        # output is the original array is wrapped exactly like a win.
        expected = self.envelope_with(self.tools)
        for agent in self.AGENTS:
            for behavior in ["no_savings", "passthrough"]:
                with self.subTest(agent=agent, behavior=behavior):
                    result = self.run_case(agent, behavior)
                    self.assertEqual(result.envelope, expected)
                    self.assertEqual(result.spawns, ["compress"])

    def test_failure_classes_pass_through(self):
        for agent in self.AGENTS:
            for behavior in ["error_disposition", "nonzero_exit", "malformed_stdout"]:
                with self.subTest(agent=agent, behavior=behavior):
                    result = self.run_case(agent, behavior)
                    self.assertEqual(result.envelope, {})
                    self.assertEqual(result.spawns, ["compress"])

    def test_missing_binary_and_malformed_stdin_pass_through(self):
        for agent in self.AGENTS:
            with self.subTest(agent=agent, case="missing"):
                result = self.run_case(agent, None)
                self.assertEqual(result.envelope, {})
                self.assertEqual(result.spawns, [])
            with self.subTest(agent=agent, case="malformed-stdin"):
                result = contract_runner.run_case(
                    corpus.SCHEMA_HOOK,
                    "this is not JSON {{",
                    corpus.SCHEMA_AGENTS[agent],
                    "applied",
                )
                self.assertEqual(result.proc.returncode, 0, result.proc.stderr)
                self.assertEqual(result.envelope, {})
                self.assertEqual(result.spawns, [])
                if os.name != "nt":
                    self.assertIn(
                        "failed to read BeforeModel payload. Passing through unchanged.",
                        result.proc.stderr,
                    )
            with self.subTest(agent=agent, case="deep-json-stdin"):
                result = contract_runner.run_case(
                    corpus.SCHEMA_HOOK,
                    _deep_json_object("llm_request"),
                    corpus.SCHEMA_AGENTS[agent],
                    "applied",
                )
                self.assertEqual(result.proc.returncode, 0, result.proc.stderr)
                self.assertEqual(result.envelope, {})
                self.assertEqual(result.spawns, [])
                if os.name != "nt":
                    self.assertIn(
                        "failed to read BeforeModel payload. Passing through unchanged.",
                        result.proc.stderr,
                    )

    def test_timeout_kills_the_subprocess_and_passes_through(self):
        result = self.run_case(
            "qwencode",
            "timeout",
            extra_env={"TOKENLESS_HOOK_TIMEOUT_SECS": "0.5"},
        )
        self.assertEqual(result.envelope, {})
        self.assertEqual(result.spawns, ["compress"])


class HookTimeoutOverrideTest(unittest.TestCase):
    def test_effective_compress_timeout_bounds_overrides(self):
        cases = [
            (None, 8.0),
            ("", 8.0),
            ("invalid", 8.0),
            ("0", 8.0),
            ("-1", 8.0),
            ("nan", 8.0),
            ("inf", 8.0),
            ("99", 8.0),
            ("8", 8.0),
            ("0.5", 0.5),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                env_patch = {} if raw is None else {"TOKENLESS_HOOK_TIMEOUT_SECS": raw}
                with mock.patch.dict(os.environ, env_patch, clear=False):
                    if raw is None:
                        os.environ.pop("TOKENLESS_HOOK_TIMEOUT_SECS", None)
                    self.assertEqual(hook_utils._effective_compress_timeout(8), expected)



class ResultUtilsReturnCodeAliasTest(unittest.TestCase):
    def test_nonzero_returncode_aliases_mark_status_error(self):
        import result_utils

        for key in ("returncode", "return_code", "exit_code", "exitCode"):
            with self.subTest(key=key):
                self.assertEqual(
                    result_utils.result_status("success", False, {key: 7}), "error"
                )
                self.assertEqual(
                    result_utils.result_status("success", False, {key: 0}), "success"
                )
                self.assertEqual(
                    result_utils.result_status("success", False, {"process": {key: 7}}),
                    "error",
                )
        self.assertEqual(
            result_utils.result_status("success", False, {"returncode": True}),
            "success",
        )
        self.assertEqual(
            result_utils.result_status("interrupted", False, {"returncode": 7}),
            "interrupted",
        )
        self.assertEqual(
            result_utils.result_status("denied", False, {"returncode": 7}),
            "denied",
        )

    def test_qwenwork_shell_response_matches_forwarded_exit_code(self):
        import importlib.util
        import result_utils

        adapter_path = os.path.join(
            os.path.dirname(os.path.dirname(corpus.HOOKS_DIR)),
            "qwenwork",
            "hook_adapter.py",
        )
        spec = importlib.util.spec_from_file_location(
            "qwenwork_hook_adapter_test", adapter_path
        )
        assert spec is not None and spec.loader is not None
        adapter_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter_mod)

        resp = adapter_mod.response(
            {
                "tool_name": "Shell",
                "tool_response": {"stderr": "failed", "returncode": 7},
            }
        )
        _, code, _ = result_utils.post_tool_payload_fields(resp)
        self.assertEqual((resp.status, code), ("error", 7))


if __name__ == "__main__":
    unittest.main()
