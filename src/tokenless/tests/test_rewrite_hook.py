#!/usr/bin/env python3
"""Protocol v2 and cross-operation tests for the Common PreTool hook."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
CONTRACT_DIR = TESTS_DIR / "contract"
sys.path.insert(0, str(CONTRACT_DIR))

import contract_runner
import corpus

sys.path.insert(0, corpus.HOOKS_DIR)
import hook_utils

RESPONSE_HOOK = REPO_ROOT / "adapters/tokenless/common/hooks/compress_response_hook.py"
MOCK_TOKENLESS = CONTRACT_DIR / "mock_tokenless.py"
QWEN_MANIFEST = REPO_ROOT / "adapters/tokenless/qwencode/qwen-extension.json.in"


def pre_tool_payload(call_id: str = "call-1") -> dict:
    payload = {
        "session_id": "session-1",
        "tool_name": "Bash",
        "tool_input": {"command": "grep error log", "timeout": 30},
    }
    if call_id:
        payload["tool_use_id"] = call_id
    return payload


def post_tool_payload(call_id: str) -> dict:
    return {
        "session_id": "session-1",
        "tool_use_id": call_id,
        "tool_name": "Bash",
        "tool_response": {
            "stdout": json.dumps({"output": "x" * 400}),
            # Qoder only replaces Bash dicts when stderr is empty.
            "stderr": "",
            "exit_code": 0,
        },
    }


class PreToolContractTest(unittest.TestCase):
    def run_case(self, behavior: str | None, call_id: str = "call-1"):
        return contract_runner.run_case(
            corpus.PRE_TOOL_HOOK,
            json.dumps(pre_tool_payload(call_id)),
            {"TOKENLESS_AGENT_ID": "qoder-cli"},
            behavior,
        )

    def test_applied_rewrite_uses_protocol_v2(self) -> None:
        result = self.run_case("applied")
        self.assertEqual(result.spawns, [corpus.PRE_TOOL_COMMAND])
        self.assertEqual(
            result.envelope,
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "tool_input": {"command": "/mock/rtk grep error log"},
                    "updatedInput": {
                        "command": "/mock/rtk grep error log",
                        "timeout": 30,
                    },
                }
            },
        )
        self.assertEqual(len(result.requests), 1)
        request = result.requests[0]
        self.assertEqual(request["protocol_version"], 2)
        self.assertEqual(request["operation"], "pre_tool")
        self.assertEqual(
            request["attribution"],
            {
                "agent_id": "qoder-cli",
                "session_id": "session-1",
                "tool_use_id": "call-1",
            },
        )
        self.assertEqual(
            request["input"],
            {
                "tool_name": "Bash",
                "arguments": {"command": "grep error log", "timeout": 30},
                "command_field": "command",
                "capabilities": {
                    "replace_arguments": True,
                    "block_and_suggest": False,
                },
            },
        )

    def test_passthrough_and_failure_classes_fail_open(self) -> None:
        for behavior in [
            "no_savings",
            "passthrough",
            "error_disposition",
            "nonzero_exit",
            "malformed_stdout",
            "old_response",
            "future_response",
        ]:
            with self.subTest(behavior=behavior):
                result = self.run_case(behavior)
                self.assertEqual(result.envelope, {})
                self.assertEqual(result.spawns, [corpus.PRE_TOOL_COMMAND])

    def test_invalid_protocol_responses_fail_open(self) -> None:
        expected_warnings = {
            "invalid_array": "tokenless compress returned malformed output",
            "string_protocol_version": (
                "tokenless compress returned an unsupported protocol version"
            ),
            "mismatched_operation": (
                "tokenless compress returned a mismatched operation"
            ),
            "missing_result": (
                "tokenless compress returned a malformed operation result"
            ),
            "non_object_result": (
                "tokenless compress returned a malformed operation result"
            ),
        }
        for behavior, warning in expected_warnings.items():
            with self.subTest(behavior=behavior):
                result = self.run_case(behavior)
                self.assertEqual(result.envelope, {})
                self.assertEqual(result.spawns, [corpus.PRE_TOOL_COMMAND])
                self.assertEqual(len(result.requests), 1)
                request = result.requests[0]
                self.assertEqual(request["operation"], "pre_tool")
                self.assertEqual(
                    request["input"]["arguments"],
                    {"command": "grep error log", "timeout": 30},
                )
                self.assertEqual(request["input"]["command_field"], "command")
                self.assertIn(warning, result.proc.stderr)

    def test_missing_binary_and_missing_call_id_do_not_spawn(self) -> None:
        self.assertEqual(self.run_case(None).envelope, {})
        missing_id = self.run_case("applied", call_id="")
        self.assertEqual(missing_id.envelope, {})
        self.assertEqual(missing_id.spawns, [])



class WorkBuddyContractTest(unittest.TestCase):
    """WorkBuddy PreToolUse contract: modifiedInput needs a decision.

    WorkBuddy/CodeBuddy hosts apply modifiedInput only together with
    permissionDecision "allow" (official PreToolUse contract and its
    troubleshooting Q5). Protocol v2 never reports rtk's permission
    verdict to the hook, so the hook cannot attest the rewrite; the safe
    default passes the original command through and
    TOKENLESS_WORKBUDDY_AUTO_ALLOW=1 opts into the bypass.
    """

    def run_case(self, behavior: str | None, extra_env: dict | None = None):
        agent_env = {"TOKENLESS_AGENT_ID": "workbuddy"}
        if extra_env:
            agent_env.update(extra_env)
        return contract_runner.run_case(
            corpus.PRE_TOOL_HOOK,
            json.dumps(pre_tool_payload()),
            agent_env,
            behavior,
        )

    def test_rewrite_passes_through_without_opt_in(self) -> None:
        """Unattested-by-default: no bypass without the explicit opt-in."""
        result = self.run_case("applied")
        self.assertEqual(result.envelope, {})
        # The gate fires before Core: no compression subprocess, no state.
        self.assertEqual(result.spawns, [])
        self.assertEqual(result.requests, [])

    def test_auto_allow_opt_in_emits_modified_input(self) -> None:
        """TOKENLESS_WORKBUDDY_AUTO_ALLOW=1 opts into the documented bypass."""
        result = self.run_case(
            "applied", {"TOKENLESS_WORKBUDDY_AUTO_ALLOW": "1"}
        )
        self.assertEqual(result.spawns, [corpus.PRE_TOOL_COMMAND])
        self.assertEqual(
            result.envelope,
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "tool_input": {"command": "/mock/rtk grep error log"},
                    "updatedInput": {
                        "command": "/mock/rtk grep error log",
                        "timeout": 30,
                    },
                    # Partial override payload: only the rewritten field,
                    # not the full input.
                    "modifiedInput": {"command": "/mock/rtk grep error log"},
                    "permissionDecision": "allow",
                    "permissionDecisionReason": (
                        "Tokenless: rtk rewrite auto-allowed via "
                        "TOKENLESS_WORKBUDDY_AUTO_ALLOW "
                        "(host confirmation bypassed)"
                    ),
                }
            },
        )
        request = result.requests[0]
        self.assertEqual(request["attribution"]["agent_id"], "workbuddy")

    def test_auto_allow_works_with_documented_idless_contract(self) -> None:
        """The documented workbuddy HookInput carries no tool-call ID.

        The official CLI, IDE and Enterprise HookInput shapes contain
        only session_id, transcript_path, cwd, permission_mode,
        hook_event_name and the event fields — no tool_use_id /
        toolCallId / call_id — so the opt-in rewrite must not depend on
        one; replaying exactly that shape must reach Core and apply.
        """
        result = contract_runner.run_case(
            corpus.PRE_TOOL_HOOK,
            json.dumps(pre_tool_payload(call_id="")),
            {
                "TOKENLESS_AGENT_ID": "workbuddy",
                "TOKENLESS_WORKBUDDY_AUTO_ALLOW": "1",
            },
            "applied",
        )
        self.assertEqual(result.spawns, [corpus.PRE_TOOL_COMMAND])
        hook_out = result.envelope.get("hookSpecificOutput", {})
        self.assertEqual(
            hook_out.get("modifiedInput"),
            {"command": "/mock/rtk grep error log"},
        )
        self.assertEqual(hook_out.get("permissionDecision"), "allow")
        # No call ID: the attribution omits the field entirely, and no
        # PreTool->PostTool optimization mark is written (an ID-less mark
        # could never be consumed).
        request = result.requests[0]
        self.assertNotIn("tool_use_id", request["attribution"])

    def test_auto_allow_opt_in_keeps_fail_open_classes(self) -> None:
        for behavior in [
            "no_savings",
            "passthrough",
            "error_disposition",
            "nonzero_exit",
            "malformed_stdout",
        ]:
            with self.subTest(behavior=behavior):
                result = self.run_case(
                    behavior, {"TOKENLESS_WORKBUDDY_AUTO_ALLOW": "1"}
                )
                self.assertEqual(result.envelope, {})
                self.assertEqual(result.spawns, [corpus.PRE_TOOL_COMMAND])

    def test_non_workbuddy_keeps_rewrite_without_decision(self) -> None:
        """Other agents keep the v2 rewrite; no WorkBuddy dialect fields.

        Their output carries no permissionDecision, so the host permission
        flow still applies to the rewritten command.
        """
        result = contract_runner.run_case(
            corpus.PRE_TOOL_HOOK,
            json.dumps(pre_tool_payload()),
            {"TOKENLESS_AGENT_ID": "claude-code"},
            "applied",
        )
        hook_out = result.envelope.get("hookSpecificOutput", {})
        self.assertEqual(
            hook_out.get("tool_input", {}).get("command"),
            "/mock/rtk grep error log",
        )
        self.assertNotIn("modifiedInput", hook_out)
        self.assertNotIn("permissionDecision", hook_out)


class HookLifecycleStateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.bin_dir = root / "bin"
        self.home.mkdir()
        self.bin_dir.mkdir()
        tokenless = self.bin_dir / "tokenless"
        shutil.copy(MOCK_TOKENLESS, tokenless)
        tokenless.chmod(tokenless.stat().st_mode | stat.S_IXUSR)
        self.request_log = root / "requests.jsonl"
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "PATH": f"{self.bin_dir}:/usr/bin:/bin",
            "LC_ALL": "C.UTF-8",
            "TOKENLESS_AGENT_ID": "qoder-cli",
            "TOKENLESS_STATS_ENABLED": "0",
            "TOKENLESS_SLS_ENABLED": "0",
            "TOKENLESS_MOCK_BEHAVIOR": "applied",
            "TOKENLESS_MOCK_REQUEST_LOG": str(self.request_log),
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_hook(self, hook: Path, payload: dict, *hook_args: str, env: dict | None = None) -> dict:
        proc = subprocess.run(
            [sys.executable, str(hook), *hook_args],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=self.env if env is None else env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout or "{}")

    def requests(self) -> list[dict]:
        with self.request_log.open() as request_log:
            return [json.loads(line) for line in request_log if line.strip()]

    def test_rtk_state_reaches_post_tool_once(self) -> None:
        rewritten = self.run_hook(corpus.PRE_TOOL_HOOK, pre_tool_payload())
        self.assertIn("hookSpecificOutput", rewritten)

        first = self.run_hook(RESPONSE_HOOK, post_tool_payload("call-1"))
        self.assertEqual(first, {})
        self.assertEqual(self.requests()[-1]["input"]["output_optimization"], "rtk")
        self.assertEqual(self.requests()[-1]["input"]["capabilities"]["recovery"]["kind"], "none")

        second = self.run_hook(RESPONSE_HOOK, post_tool_payload("call-1"))
        self.assertEqual(
            second["hookSpecificOutput"]["updatedToolOutput"],
            {
                "stdout": json.dumps({"output": "x" * 20}, separators=(",", ":")),
                "stderr": "",
                "exit_code": 0,
            },
        )
        self.assertEqual(self.requests()[-1]["input"]["output_optimization"], "none")

    def test_state_is_isolated_by_tool_call(self) -> None:
        self.run_hook(corpus.PRE_TOOL_HOOK, pre_tool_payload("call-a"))

        other = self.run_hook(RESPONSE_HOOK, post_tool_payload("call-b"))
        self.assertIn("hookSpecificOutput", other)
        self.assertEqual(self.requests()[-1]["input"]["output_optimization"], "none")

        matching = self.run_hook(RESPONSE_HOOK, post_tool_payload("call-a"))
        self.assertEqual(matching, {})
        self.assertEqual(self.requests()[-1]["input"]["output_optimization"], "rtk")

    def test_rewrite_is_not_applied_when_state_cannot_be_written(self) -> None:
        tokenless_dir = self.home / ".tokenless"
        tokenless_dir.mkdir()
        (tokenless_dir / "hook-state").write_text("not a directory")
        output = self.run_hook(corpus.PRE_TOOL_HOOK, pre_tool_payload())
        self.assertEqual(output, {})

    def test_command_agent_id_keeps_lifecycle_state_stable(self) -> None:
        env = {key: value for key, value in self.env.items() if key != "TOKENLESS_AGENT_ID"}
        self.run_hook(
            corpus.PRE_TOOL_HOOK,
            pre_tool_payload(),
            "--agent-id",
            "copilot-shell",
            env=env,
        )
        self.run_hook(
            RESPONSE_HOOK,
            post_tool_payload("call-1"),
            "--agent-id",
            "copilot-shell",
            env=env,
        )
        requests = self.requests()
        self.assertEqual(requests[-2]["attribution"]["agent_id"], "copilot-shell")
        self.assertEqual(requests[-1]["attribution"]["agent_id"], "copilot-shell")
        self.assertEqual(requests[-1]["input"]["output_optimization"], "rtk")

    def test_recovery_only_skips_adapters_without_recovery(self) -> None:
        output = self.run_hook(
            corpus.PRE_TOOL_HOOK, pre_tool_payload(), "--agent-id", "qoder-cli",
            "--recovery-only",
        )
        self.assertEqual(output, {})
        self.assertFalse(self.request_log.exists())

    def test_qwenwork_rewrite_and_response_share_rtk_state(self) -> None:
        rewritten = self.run_hook(
            corpus.PRE_TOOL_HOOK, pre_tool_payload(), "--agent-id", "qwenwork"
        )
        self.assertEqual(
            rewritten["hookSpecificOutput"]["updatedInput"],
            {"command": "/mock/rtk grep error log", "timeout": 30},
        )
        output = self.run_hook(
            RESPONSE_HOOK, post_tool_payload("call-1"), "--agent-id", "qwenwork"
        )
        self.assertEqual(output, {})
        requests = self.requests()
        self.assertEqual(len(requests), 2)
        for request in requests:
            self.assertEqual(request["attribution"]["agent_id"], "qwenwork")
            self.assertEqual(request["attribution"]["tool_use_id"], "call-1")
        self.assertEqual(requests[-1]["input"]["output_optimization"], "rtk")
        self.assertEqual(requests[-1]["input"]["capabilities"]["recovery"]["kind"], "none")

    def test_workbuddy_default_skip_writes_no_state(self) -> None:
        """The WorkBuddy default pass-through leaves the ledger untouched.

        Without TOKENLESS_WORKBUDDY_AUTO_ALLOW the PreTool gate fires
        before Core, so no rtk state is persisted and the PostTool hook
        still sees an unoptimized result.
        """
        env = {**self.env, "TOKENLESS_AGENT_ID": "workbuddy"}
        output = self.run_hook(
            corpus.PRE_TOOL_HOOK, pre_tool_payload(), env=env
        )
        self.assertEqual(output, {})

        self.run_hook(RESPONSE_HOOK, post_tool_payload("call-1"), env=env)
        self.assertEqual(len(self.requests()), 1)
        self.assertEqual(self.requests()[-1]["operation"], "post_tool")
        self.assertEqual(
            self.requests()[-1]["input"]["output_optimization"], "none"
        )

    def test_abandoned_state_is_bounded_on_next_rewrite(self) -> None:
        state_dir = self.home / ".tokenless" / "hook-state"
        state_dir.mkdir(parents=True)
        stale = state_dir / "stale"
        stale.write_text("rtk\n")
        stale_time = stale.stat().st_mtime - 25 * 60 * 60
        os.utime(stale, (stale_time, stale_time))
        claimed = state_dir / "claimed.consuming.1234"
        claimed.write_text("rtk\n")
        crashed = state_dir / "crashed.consuming.5678"
        crashed.write_text("rtk\n")
        os.utime(crashed, (stale_time, stale_time))
        for index in range(1025):
            (state_dir / f"abandoned-{index:04}").write_text("rtk\n")

        self.run_hook(corpus.PRE_TOOL_HOOK, pre_tool_payload())

        self.assertFalse(stale.exists())
        self.assertTrue(claimed.exists())
        self.assertFalse(crashed.exists())
        unclaimed = [path for path in state_dir.iterdir() if ".consuming." not in path.name]
        self.assertLessEqual(len(unclaimed), 1024)

    def test_qwen_lifecycle_commands_pin_agent_id(self) -> None:
        manifest = json.loads(QWEN_MANIFEST.read_text().replace("@VERSION@", "test"))
        rewrite = manifest["hooks"]["PreToolUse"][1]["hooks"][0]["command"]
        response = manifest["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
        self.assertIn("rewrite_hook.py --agent-id qwencode", rewrite)
        self.assertIn("compress_response_hook.py --agent-id qwencode", response)

    def test_post_tool_replacement_capability_by_host(self) -> None:
        from unittest.mock import patch

        adapters_dir = Path(__file__).resolve().parents[1] / "adapters" / "tokenless"
        hooks_dir = adapters_dir / "common" / "hooks"
        sys.path.insert(0, str(hooks_dir))
        sys.path.insert(0, str(adapters_dir))
        try:
            import hook_dispatch

            for agent_id in ("codex", "qwencode", "copilot-shell", "unknown"):
                adapter = hook_dispatch.load_adapter(agent_id)
                self.assertTrue(hasattr(adapter, "post_tool_replacement_capability"), agent_id)
                self.assertEqual(adapter.post_tool_replacement_capability(), "none", agent_id)

            for agent_id in ("qoder-cli", "qwenwork", "opencode"):
                adapter = hook_dispatch.load_adapter(agent_id)
                self.assertTrue(hasattr(adapter, "post_tool_replacement_capability"), agent_id)
                with patch.object(adapter, "recovery_available", return_value=True):
                    self.assertEqual(
                        adapter.post_tool_replacement_capability(), "full_retrievable", agent_id
                    )
                with patch.object(adapter, "recovery_available", return_value=False):
                    self.assertEqual(
                        adapter.post_tool_replacement_capability(), "lossless_only", agent_id
                    )

            claude_adapter = hook_dispatch.load_adapter("claude-code")
            self.assertTrue(hasattr(claude_adapter, "post_tool_replacement_capability"))
            with (
                patch.object(claude_adapter, "_claude_supports_replacement", return_value=False),
                patch.object(claude_adapter, "recovery_available", return_value=True),
            ):
                self.assertEqual(claude_adapter.post_tool_replacement_capability(), "none")
            with (
                patch.object(claude_adapter, "_claude_supports_replacement", return_value=True),
                patch.object(claude_adapter, "recovery_available", return_value=True),
            ):
                self.assertEqual(
                    claude_adapter.post_tool_replacement_capability(), "full_retrievable"
                )
            with (
                patch.object(claude_adapter, "_claude_supports_replacement", return_value=True),
                patch.object(claude_adapter, "recovery_available", return_value=False),
            ):
                self.assertEqual(
                    claude_adapter.post_tool_replacement_capability(), "lossless_only"
                )

            cosh_adapter = hook_dispatch.load_adapter("cosh-ng")
            self.assertTrue(hasattr(cosh_adapter, "post_tool_replacement_capability"))
            with (
                patch.object(cosh_adapter, "detect_cosh_ng_runtime", return_value=None),
                patch.object(cosh_adapter, "recovery_available", return_value=True),
            ):
                self.assertEqual(cosh_adapter.post_tool_replacement_capability(), "none")
            with (
                patch.object(cosh_adapter, "detect_cosh_ng_runtime", return_value=(0, 21, 0)),
                patch.object(cosh_adapter, "recovery_available", return_value=True),
            ):
                self.assertEqual(
                    cosh_adapter.post_tool_replacement_capability(), "full_retrievable"
                )
            with (
                patch.object(cosh_adapter, "detect_cosh_ng_runtime", return_value=(0, 21, 0)),
                patch.object(cosh_adapter, "recovery_available", return_value=False),
            ):
                self.assertEqual(cosh_adapter.post_tool_replacement_capability(), "lossless_only")
        finally:
            sys.path.remove(str(adapters_dir))
            sys.path.remove(str(hooks_dir))

        for agent_id, expected_cap in (
            ("codex", "none"),
            ("qwencode", "none"),
            ("copilot-shell", "none"),
            ("unknown", "none"),
            ("qoder-cli", None),
            ("qwenwork", None),
            ("opencode", None),
        ):
            with self.subTest(agent_id=agent_id):
                self.request_log.unlink(missing_ok=True)
                self.run_hook(
                    corpus.PRE_TOOL_HOOK, pre_tool_payload(), "--agent-id", agent_id
                )
                caps = self.requests()[-1]["input"]["capabilities"]
                self.assertEqual(caps.get("post_tool_replacement"), expected_cap)

        for version, expected_cap in (("2.1.120", "none"), ("2.1.121", None)):
            with self.subTest(claude_version=version):
                self.request_log.unlink(missing_ok=True)
                mock_claude = self.bin_dir / "claude"
                mock_claude.write_text(f"#!/bin/sh\necho '{version}'\n")
                mock_claude.chmod(0o755)
                cache_file = self.home / ".tokenless" / ".claude-version"
                cache_file.unlink(missing_ok=True)
                self.run_hook(
                    corpus.PRE_TOOL_HOOK, pre_tool_payload(), "--agent-id", "claude-code"
                )
                caps = self.requests()[-1]["input"]["capabilities"]
                self.assertEqual(caps.get("post_tool_replacement"), expected_cap)

        for cosh_version, expected_cap in (("", "none"), ("0.21.0", None)):
            with self.subTest(cosh_version=cosh_version):
                self.request_log.unlink(missing_ok=True)
                env = {
                    k: v
                    for k, v in self.env.items()
                    if k not in ("COSH_NG_VERSION", "COSH_RUNTIME")
                }
                if cosh_version:
                    env["COSH_NG_VERSION"] = cosh_version
                self.run_hook(
                    corpus.PRE_TOOL_HOOK,
                    pre_tool_payload(),
                    "--agent-id",
                    "cosh-ng",
                    env=env,
                )
                caps = self.requests()[-1]["input"]["capabilities"]
                self.assertEqual(caps.get("post_tool_replacement"), expected_cap)

    def test_post_tool_replacement_downgrades_to_lossless_only_without_recovery(self) -> None:
        # Install mock tokenless only under ~/.local/bin (outside PATH) so
        # resolve_binary finds it while tokenless_retrieve_command_available()
        # returns False, regardless of any host-installed /usr/bin/tokenless.
        local_bin = self.home / ".local" / "bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        mock_src = MOCK_TOKENLESS.read_text()
        shebang_body = mock_src.split("\n", 1)[1] if mock_src.startswith("#!") else mock_src
        fallback_tokenless = local_bin / "tokenless"
        fallback_tokenless.write_text(f"#!{sys.executable}\n{shebang_body}")
        fallback_tokenless.chmod(0o755)

        isolated_path = Path(self.tmp.name) / "no-tokenless-path"
        isolated_path.mkdir()
        mock_claude = isolated_path / "claude"
        mock_claude.write_text("#!/bin/sh\necho '2.1.121'\n")
        mock_claude.chmod(0o755)

        base_env = {
            k: v
            for k, v in self.env.items()
            if k not in ("COSH_NG_VERSION", "COSH_RUNTIME", "QODER_PLUGIN_ROOT")
        }
        base_env["PATH"] = str(isolated_path)

        for agent_id, extra_env in (
            ("qoder-cli", {}),
            ("opencode", {}),
            ("qwenwork", {}),
            ("claude-code", {}),
            ("cosh-ng", {"COSH_NG_VERSION": "0.21.0"}),
        ):
            with self.subTest(agent_id=agent_id, mode="fallback_off_path"):
                self.request_log.unlink(missing_ok=True)
                (self.home / ".tokenless" / ".claude-version").unlink(missing_ok=True)
                self.run_hook(
                    corpus.PRE_TOOL_HOOK,
                    pre_tool_payload(),
                    "--agent-id",
                    agent_id,
                    env={**base_env, **extra_env},
                )
                caps = self.requests()[-1]["input"]["capabilities"]
                self.assertEqual(caps.get("post_tool_replacement"), "lossless_only")

        # QwenWork private-bin installs without a valid recovery bridge also
        # lack shell recovery even when a separate tokenless exists on PATH.
        plugin_root = Path(self.tmp.name) / "qwenwork-plugin"
        private_bin = plugin_root / "bin"
        private_bin.mkdir(parents=True)
        private_tokenless = private_bin / "tokenless"
        private_tokenless.write_text(f"#!{sys.executable}\n{shebang_body}")
        private_tokenless.chmod(0o755)
        self.request_log.unlink(missing_ok=True)
        self.run_hook(
            corpus.PRE_TOOL_HOOK,
            pre_tool_payload(),
            "--agent-id",
            "qwenwork",
            env={**self.env, "QODER_PLUGIN_ROOT": str(plugin_root)},
        )
        caps = self.requests()[-1]["input"]["capabilities"]
        self.assertEqual(caps.get("post_tool_replacement"), "lossless_only")


@unittest.skipUnless(os.name == "posix", "POSIX process groups required")
class IsolatedRewriteProcessTest(unittest.TestCase):
    def test_child_owns_its_session_and_keeps_all_streams(self) -> None:
        code = (
            "import json,os,sys; "
            "print(json.dumps([os.getpid(),os.getpgrp(),os.getsid(0),sys.stdin.read()])); "
            "sys.stderr.write('diagnostic')"
        )
        result = hook_utils._run_in_group([sys.executable, "-c", code], "request", 3)
        pid, group, session, received = json.loads(result.stdout)
        self.assertEqual((group, session), (pid, pid))
        self.assertNotEqual(group, os.getpgrp())
        self.assertEqual(received, "request")
        self.assertEqual(result.stderr, "diagnostic")
        self.assertEqual(result.returncode, 0)

    def test_outer_timeout_ends_descendants_holding_output_pipes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "survived"
            ready = Path(tmp) / "ready"
            descendant = (
                "import pathlib,time; time.sleep(1); "
                f"pathlib.Path({str(marker)!r}).write_text('survived')"
            )
            code = (
                "import pathlib,subprocess,sys,time; "
                f"child=subprocess.Popen([sys.executable,'-c',{descendant!r}]); "
                f"pathlib.Path({str(ready)!r}).write_text(str(child.pid)); "
                "time.sleep(60)"
            )
            started = time.monotonic()
            result = hook_utils.run(
                [sys.executable, "-c", code], "", timeout=0.3, isolated=True
            )
            self.assertIsNone(result)
            self.assertTrue(ready.is_file(), "descendant did not start")
            self.assertLess(time.monotonic() - started, 2)
            time.sleep(1.1)
            self.assertFalse(marker.exists(), "descendant survived the timeout")

    def test_timeout_does_not_drain_pipes_held_by_detached_descendants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "detached-pid"
            child = (
                "import pathlib,subprocess,sys,time; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],"
                "start_new_session=True); "
                f"pathlib.Path({str(marker)!r}).write_text(str(p.pid)); "
                "time.sleep(60)"
            )
            probe = (
                "import sys; "
                f"sys.path.insert(0,{corpus.HOOKS_DIR!r}); "
                "import hook_utils; "
                f"result=hook_utils.run([sys.executable,'-c',{child!r}],"
                "'',timeout=1,isolated=True); print(result is None)"
            )
            with subprocess.Popen(
                [sys.executable, "-c", probe],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as supervisor:
                try:
                    stdout, stderr = supervisor.communicate(timeout=4)
                    self.assertEqual(supervisor.returncode, 0, stderr)
                    self.assertEqual(stdout.strip(), "True")
                    self.assertTrue(marker.is_file(), "detached child did not start")
                finally:
                    if supervisor.poll() is None:
                        supervisor.kill()
                        supervisor.wait(timeout=1)
                    if marker.is_file():
                        try:
                            os.kill(int(marker.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass


@unittest.skipUnless(
    os.path.exists(corpus.DEBUG_TOKENLESS_BIN),
    "tokenless debug binary not built",
)
class RealCorePreToolTest(unittest.TestCase):

    @unittest.skipUnless(os.name == "posix", "POSIX process groups required")
    def test_rewrite_deadline_survives_a_killed_python_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            if any((parent / ".claude").exists() for parent in [root, *root.parents]):
                self.skipTest("temporary directory has a .claude ancestor")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            pids = root / "pids"
            git = bin_dir / "git"
            git.write_text(
                '#!/bin/sh\necho "$PPID $$" > "$TOKENLESS_TEST_PIDS"\nexec sleep 60\n'
            )
            git.chmod(0o700)
            env = {
                **os.environ,
                "PATH": f"{bin_dir}:/usr/bin:/bin",
                "TOKENLESS_DATA_DIR": str(root / "data"),
                "TOKENLESS_TEST_PIDS": str(pids),
                "TOKENLESS_STATS_ENABLED": "0",
                "TOKENLESS_SLS_ENABLED": "0",
            }
            request = hook_utils.build_pre_tool_request(
                {"command": "git status"}, "qwenwork", "Bash", "command"
            )
            code = (
                "import json,sys; "
                f"sys.path.insert(0,{corpus.HOOKS_DIR!r}); "
                "from hook_utils import run_compress; "
                f"run_compress({corpus.DEBUG_TOKENLESS_BIN!r},json.load(sys.stdin),8,'pre_tool')"
            )
            with subprocess.Popen(
                [sys.executable, "-c", code],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                cwd=root,
            ) as hook:
                try:
                    hook.stdin.write(json.dumps(request))
                    hook.stdin.close()
                    deadline = time.monotonic() + 3
                    while (
                        not pids.exists() or not pids.stat().st_size
                    ) and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(pids.exists(), "RTK did not start the stalled git")
                    rewrite_pid, git_pid = map(int, pids.read_text().split())
                    hook.kill()
                    hook.wait(timeout=1)
                    deadline = time.monotonic() + 7
                    while time.monotonic() < deadline:
                        proc_stat = Path(f"/proc/{git_pid}/stat")
                        if proc_stat.exists():
                            # Containers may leave dead orphans unreaped.
                            state = proc_stat.read_text().rsplit(")", 1)[1].split()[0]
                            if state in {"Z", "X"}:
                                break
                        try:
                            os.kill(git_pid, 0)
                        except ProcessLookupError:
                            break
                        time.sleep(0.05)
                    else:
                        os.killpg(rewrite_pid, signal.SIGKILL)
                        self.fail("stalled git survived the rewrite deadline")
                finally:
                    if hook.poll() is None:
                        hook.kill()
                        hook.wait(timeout=1)

    def test_core_owns_rtk_execution_and_path_anchoring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            bin_dir = root / "bin"
            home.mkdir()
            bin_dir.mkdir()
            os.symlink(corpus.DEBUG_TOKENLESS_BIN, bin_dir / "tokenless")
            # RTK is embedded: a stray PATH rtk must neither rewrite nor run.
            rtk = bin_dir / "rtk"
            rtk.write_text("#!/bin/sh\nexit 97\n")
            rtk.chmod(rtk.stat().st_mode | stat.S_IXUSR)
            env = {
                **os.environ,
                "HOME": str(home),
                "PATH": f"{bin_dir}:/usr/bin:/bin",
                "TOKENLESS_DATA_DIR": str(root / "data"),
                "TOKENLESS_AGENT_ID": "qoder-cli",
                "TOKENLESS_STATS_ENABLED": "0",
                "TOKENLESS_SLS_ENABLED": "0",
            }
            payload = pre_tool_payload()
            payload["tool_input"]["command"] = "git status"
            proc = subprocess.run(
                [sys.executable, corpus.PRE_TOOL_HOOK],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            output = json.loads(proc.stdout)["hookSpecificOutput"]
            command = output["tool_input"]["command"]
            tokens = shlex.split(command)
            rtk_index = tokens.index("rtk")
            launcher = Path(tokens[rtk_index - 1])
            self.assertTrue(launcher.is_absolute())
            self.assertEqual(
                launcher.resolve(), Path(corpus.DEBUG_TOKENLESS_BIN).resolve()
            )
            self.assertEqual(tokens[rtk_index:], ["rtk", "git", "status"])
            self.assertIn("TOKENLESS_AGENT_ID=qoder-cli", command)
            self.assertEqual(output["updatedInput"]["timeout"], 30)
            for command in ["grep error log", "env LANG=C timeout 30 rg --files"]:
                payload["tool_input"]["command"] = command
                proc = subprocess.run(
                    [sys.executable, corpus.PRE_TOOL_HOOK], input=json.dumps(payload),
                    capture_output=True, text=True, env=env, timeout=15,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout), {})


if __name__ == "__main__":
    unittest.main()
