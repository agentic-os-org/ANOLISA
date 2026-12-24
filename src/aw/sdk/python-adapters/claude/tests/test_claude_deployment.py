"""Exercise the packaged Claude worker entry with actual offline CLI output."""

import asyncio
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aw_sdk import AwError

FIXTURE = json.loads(
    (Path(__file__).resolve().parents[3] / "tests/fixtures/deployment.json").read_text()
)
BINARY = os.environ["AW_TEST_BINARY"]
HTTP_HOSTS = ["llm-gateway.internal.:8080", "llm-gateway.internal"]


class ClaudeDeployment(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="aw-claude-descriptor-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "config.json"
        self.descriptor = self.root / "descriptor.json"
        # Cooperative workers must lead their own session; emulate setsid here.
        for name in ("getpgrp", "getsid"):
            patcher = patch(f"aw_sdk_claude.os.{name}", return_value=os.getpid())
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, input_enabled: bool) -> None:
        document = deepcopy(FIXTURE["configuration"])
        document["spec"]["agents"]["app"]["adapter"] = "claude-sdk"
        if input_enabled:
            document["spec"]["agents"]["app"]["claude_sdk"] = {
                "allow_plaintext_http_hosts": HTTP_HOSTS
            }
        document["spec"]["daemon"]["state_dir"] = str(self.root / "state")
        document["spec"]["events"]["input.submit"] = {
            "enabled": input_enabled, "required": input_enabled, "steps": []
        }
        self.config.write_text(json.dumps(document))
        self.config.chmod(0o600)

    def compile(self) -> dict:
        result = subprocess.run(
            [BINARY, "config", "descriptor", "--config", str(self.config),
             "--agent", "app", "--profile", "claude-resident-hooks"],
            check=True, capture_output=True, timeout=10,
        )
        self.descriptor.unlink(missing_ok=True)
        self.descriptor.write_bytes(result.stdout)
        self.descriptor.chmod(0o400 if "allow_plaintext_http_hosts" in json.loads(result.stdout) else 0o600)
        return json.loads(result.stdout)

    def test_descriptor_and_parser_select_the_same_required_worker(self) -> None:
        from aw_sdk.claude import ResidentClaude as CompatResidentClaude
        from aw_sdk_claude import ResidentClaude
        from aw_sdk_claude._native.aw_sdk_scope import PROFILE

        self.assertIs(CompatResidentClaude, ResidentClaude)

        for enabled in (False, True):
            self.write(enabled)
            descriptor = self.compile()
            self.assertEqual(descriptor["profile"], PROFILE)
            self.assertEqual(descriptor["availability"], "required")
            with patch(
                "aw_sdk.configuration.subprocess.Popen",
                side_effect=AssertionError("cold-start subprocess"),
            ):
                worker = ResidentClaude.from_config(
                    str(self.config), descriptor_file=str(self.descriptor), executable="/missing/aw"
                )
            parsed = ResidentClaude.from_config(str(self.config), executable=BINARY)
            for candidate in (worker, parsed):
                self.assertEqual(candidate._http_hosts, HTTP_HOSTS if enabled else [])
                instance = candidate.instance
                self.assertEqual(instance.target, "app")
                self.assertEqual(instance.endpoint, str(self.root / "state/io.sock"))
                self.assertEqual(instance.availability, "required")
                self.assertEqual(
                    {key: instance.capabilities[key] for key in PROFILE}, PROFILE
                )
                self.assertEqual("input.submit" in instance.capabilities["events"], enabled)
                self.assertEqual(instance.capabilities["events"]["turn.stop"], ["observe", "block"])
                self.assertEqual(
                    instance.capabilities["events"]["tool.before"],
                    ["observe", "block", "replace_input"],
                )

    def test_configuration_preserves_crlf_bytes_for_service_registration(self) -> None:
        from aw_sdk_claude import ResidentClaude

        self.write(False)
        original = self.config.read_bytes().replace(b"\n", b"\r\n")
        self.config.write_bytes(original)
        worker = ResidentClaude.from_config(str(self.config), executable=BINARY)
        self.assertEqual(worker.instance.config, original.decode("utf-8"))

    def test_direct_transport_is_explicit_in_both_configuration_paths(self) -> None:
        from aw_sdk_claude import ResidentClaude

        self.write(False)
        document = json.loads(self.config.read_text())
        document["spec"]["agents"]["app"]["claude_sdk"] = {"model_transport": "direct"}
        self.config.write_text(json.dumps(document))
        self.assertEqual(self.compile()["model_transport"], "direct")
        with self.assertRaisesRegex(AwError, "sdk_descriptor_read_only_required"):
            ResidentClaude.from_config(str(self.config), descriptor_file=str(self.descriptor))
        self.descriptor.chmod(0o400)
        for descriptor in (None, str(self.descriptor)):
            worker = ResidentClaude.from_config(str(self.config), descriptor_file=descriptor,
                                               executable=BINARY, target="app")
            self.assertEqual(worker._model_transport, "direct")

    def test_descriptor_profile_and_configuration_must_match(self) -> None:
        from aw_sdk.claude import ResidentClaude

        self.write(True)
        descriptor = self.compile()
        self.descriptor.chmod(0o600)
        with self.assertRaisesRegex(AwError, "sdk_descriptor_read_only_required"):
            ResidentClaude.from_config(str(self.config), descriptor_file=str(self.descriptor))
        descriptor["profile"]["version"] = "0.2.88"
        self.descriptor.write_text(json.dumps(descriptor))
        with self.assertRaisesRegex(AwError, "sdk_descriptor_profile_mismatch"):
            ResidentClaude.from_config(str(self.config), descriptor_file=str(self.descriptor))
        descriptor = self.compile()
        self.descriptor.chmod(0o600)
        for invalid in (None, "host", ["*.internal"], ["host:99999"], ["[host]:80"], ["192.0.2.1.:80"]):
            descriptor["allow_plaintext_http_hosts"] = invalid
            self.descriptor.write_text(json.dumps(descriptor))
            with self.assertRaisesRegex(AwError, "sdk_descriptor_invalid"):
                ResidentClaude.from_config(str(self.config), descriptor_file=str(self.descriptor))
        self.compile()
        self.config.write_text(self.config.read_text().replace("llm-gateway.internal", "other.internal"))
        with self.assertRaisesRegex(AwError, "sdk_descriptor_stale"):
            ResidentClaude.from_config(str(self.config), descriptor_file=str(self.descriptor))

    def test_worker_rejects_shared_process_group_without_setsid(self) -> None:
        from aw_sdk_claude import ResidentClaude

        for name in ("getpgrp", "getsid"):
            with patch(f"aw_sdk_claude.os.{name}", return_value=os.getpid() + 1):
                with self.assertRaisesRegex(
                    RuntimeError, "Cooperative Claude requires an isolated process started with setsid"
                ):
                    ResidentClaude(endpoint=str(self.root / "state/aw.sock"), target="app")


class ClaudeWorkerLifecycleGuards(unittest.IsolatedAsyncioTestCase):
    @contextmanager
    def sdk_stubs(self):
        @dataclass
        class Options:
            cwd: str | None = None
            env: dict = field(default_factory=dict)
            mcp_servers: dict = field(default_factory=dict)
            hooks: dict | None = None
            can_use_tool: object = None
            permission_prompt_tool_name: str | None = None
            setting_sources: list | None = None

        class ClientStub:
            def __init__(self, options: Options) -> None:
                self.options = options
                self._query = None

            async def interrupt(self) -> None:
                raise RuntimeError("Not connected. Call connect() first.")

        anyio_stub = ModuleType("anyio")
        anyio_stub.CancelScope = lambda *, shield: nullcontext()
        sdk_stub = ModuleType("claude_agent_sdk")
        sdk_stub.__dict__.update(
            ClaudeAgentOptions=Options,
            ClaudeSDKClient=ClientStub,
            HookMatcher=dict,
            PermissionResultDeny=dict,
            ResultMessage=type("ResultMessage", (), {}),
            SdkMcpTool=object,
            Transport=object,
            create_sdk_mcp_server=lambda *args, **kwargs: {},
        )
        internal_stub = ModuleType("claude_agent_sdk._internal")
        transport_pkg = ModuleType("claude_agent_sdk._internal.transport")
        subprocess_stub = ModuleType("claude_agent_sdk._internal.transport.subprocess_cli")
        subprocess_stub.SubprocessCLITransport = object
        pid = os.getpid()
        with (
            patch.dict(
                sys.modules,
                {
                    "anyio": anyio_stub,
                    "httpx": ModuleType("httpx"),
                    "claude_agent_sdk": sdk_stub,
                    "claude_agent_sdk._internal": internal_stub,
                    "claude_agent_sdk._internal.transport": transport_pkg,
                    "claude_agent_sdk._internal.transport.subprocess_cli": subprocess_stub,
                },
            ),
            patch("aw_sdk_claude.os.getpgrp", return_value=pid),
            patch("aw_sdk_claude.os.getsid", return_value=pid),
            patch("os.getpgrp", return_value=pid),
            patch("os.getsid", return_value=pid),
        ):
            yield Options

    async def test_hook_assurance_applies_to_the_selected_tool_and_phase(self) -> None:
        with self.sdk_stubs():
            from aw_sdk_claude._native.aw_claude import Bridge

            before = {"event": "tool.before", "step": "check", "assurance": "enforce",
                      "on_error": "block", "budget_ms": 100, "replace_result": False,
                      "step_tools": ["native:claude-sdk:Bash"]}
            after = {"event": "tool.after", "step": "compact", "assurance": "best_effort",
                     "on_error": "report", "budget_ms": 100, "replace_result": True}
            bridge = Bridge({"hooks": [before, after]}, launch_bound=False)
            self.assertTrue(bridge.guards_input("Bash"))
            self.assertFalse(bridge.guards_input("Read"))
            bridge.bind_settings({"effective": {"hooks": {"PreToolUse": [{"matcher": "Bash|Write", "hooks": [{}]}]}}})
            bridge._invoke = AsyncMock(return_value={})
            payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "true"}}
            denied = await bridge.callback(payload, None, {})
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
            bridge._invoke.assert_awaited_once_with(before, payload)
            self.assertEqual(await bridge.callback({**payload, "tool_name": "Read"}, None, {}), {})
            bridge.bind_settings({"effective": {"hooks": {"PreToolUse": [
                {"matcher": "^Read(File)?$", "hooks": [{}]}]}}})
            self.assertEqual(await bridge.callback(payload, None, {}), {})
            bridge.set_routes([{**before, "assurance": "best_effort"}])
            self.assertEqual(await bridge.callback(payload, None, {}), {})
            del bridge._invoke
            bridge.set_routes([after])
            self.assertFalse(bridge.guards_input("Bash"))
            bridge._transport = AsyncMock(side_effect=AwError("connection_lost"))
            self.assertEqual(await bridge.callback({"hook_event_name": "PostToolUse",
                                                   "tool_use_id": "call"}, "call", {}), {})
            bridge._transport.assert_awaited_once()

    async def test_optional_pretool_keeps_host_and_aw_matchers_separate(self) -> None:
        with self.sdk_stubs() as Options:
            from aw_sdk_claude import ResidentClaude
            from claude_agent_sdk import ClaudeSDKClient

            worker = ResidentClaude(
                endpoint="/tmp/aw-optional.sock",
                target="app",
                availability="native_fallback",
            )
            hook = {
                "event": "tool.before",
                "step": "observe",
                "assurance": "best_effort",
                "on_error": "report",
                "budget_ms": 100,
                "replace_result": False,
            }
            routes = {"hooks": [hook]}
            worker.instance.state = "ready"
            worker.instance.connection = {"routes": routes}
            task = AsyncMock()

            async def open_task(*, install: Callable, **kwargs: object) -> AsyncMock:
                self.assertTrue(install(routes))
                return task

            worker.instance.task = open_task
            local = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "updatedInput": {"file_path": "local.txt"},
                }
            }
            host = AsyncMock(return_value=local)
            client = worker.create_client(
                Options(hooks={"PreToolUse": [{"hooks": [host]}]})
            )
            with (
                patch.object(ClaudeSDKClient, "connect", new=AsyncMock(), create=True),
                patch.object(
                    ClaudeSDKClient, "disconnect", new=AsyncMock(), create=True
                ),
            ):
                await client.connect()
                try:
                    first, second = client.options.hooks["PreToolUse"]
                    (native,) = first["hooks"]
                    (observe,) = second["hooks"]
                    self.assertIs(native, host)
                    payload = {
                        "hook_event_name": "PreToolUse",
                        "tool_name": "Read",
                        "tool_use_id": "call",
                        "tool_input": {},
                    }
                    for result in [(0, b"", b""), (2, b'"deny"', b"")]:
                        task.invoke_native.return_value = result
                        self.assertEqual(await native(payload, "call", {}), local)
                        self.assertEqual(await observe(payload, "call", {}), {})
                    self.assertEqual(await observe(payload, "mismatch", {}), {})
                    self.assertEqual(task.invoke_native.await_count, 2)
                    task.invoke_native.side_effect = AwError("ECONNRESET")
                    self.assertEqual(await observe(payload, "call", {}), {})
                finally:
                    await client.disconnect()

    async def test_attached_optional_post_survives_transport_loss(self) -> None:
        with self.sdk_stubs() as Options:
            from aw_sdk_claude import ResidentClaude
            from aw_sdk_claude.optional import OptionalToolClient
            from claude_agent_sdk import ClaudeSDKClient

            worker = ResidentClaude(endpoint="/tmp/aw-optional.sock", target="app",
                                    availability="native_fallback")
            hook = {"event": "tool.after", "step": "compact", "assurance": "best_effort",
                    "budget_ms": 100, "replace_result": True, "on_error": "report"}
            snapshot = {"hooks": [hook]}
            worker.instance.state = "ready"
            worker.instance.connection = {"routes": snapshot}
            task = AsyncMock()

            async def open_task(*, install, **kwargs):
                self.assertTrue(install(snapshot))
                return task

            worker.instance.task = open_task
            original = object()
            client = worker.create_client(Options(hooks={"PreToolUse": [original]}))
            self.assertIsInstance(client, OptionalToolClient)
            with (patch.object(ClaudeSDKClient, "connect", new=AsyncMock(), create=True),
                  patch.object(ClaudeSDKClient, "disconnect", new=AsyncMock(), create=True)):
                await client.connect()
                self.assertEqual(client.options.hooks["PreToolUse"], [original])
                callback, = client.options.hooks["PostToolUse"][0]["hooks"]
                payload = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                           "tool_response": {"stdout": "a long result"}, "tool_use_id": "call"}
                replacement = {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                       "updatedToolOutput": {"stdout": "short"}}}
                task.invoke_native.return_value = (0, json.dumps(replacement).encode(), b"")
                self.assertEqual(await callback(payload, "call", {}), replacement)
                task.invoke_native.side_effect = AwError("connection_lost", unavailable=True)
                self.assertEqual(await callback(payload, "call", {}), {})
                self.assertEqual(payload["tool_response"]["stdout"], "a long result")
                await client.disconnect()
                task.close_attachment.assert_awaited_once()

    async def test_optional_detached_client_preserves_native_hooks(self) -> None:
        with self.sdk_stubs() as Options:
            from aw_sdk_claude import ResidentClaude
            from aw_sdk_claude._native.aw_resident import DetachedClient

            worker = ResidentClaude(endpoint="/tmp/aw-optional.sock", target="app",
                                    availability="native_fallback")
            options = Options(hooks={"PreToolUse": [object()]})
            client = worker.create_client(options)
            self.assertIsInstance(client, DetachedClient)
            self.assertIs(client.options, options)
            await worker.close()
            with self.assertRaisesRegex(RuntimeError, "closed"):
                await client.connect()

    async def test_precompact_shares_metadata_and_continues_after_failure(self) -> None:
        with self.sdk_stubs():
            from aw_sdk_claude._native.aw_claude import Bridge

            hooks = [
                dict(event="compact.before", step=step, budget_ms=500, on_error="report",
                     assurance="best_effort", replace_result=False)
                for step in ("first", "second")
            ]
            bridge = Bridge({"hooks": hooks}, launch_bound=False)
            bridge._transport = AsyncMock(side_effect=[TimeoutError, (0, b""), (2, b""), (0, b"")])
            ids = set()
            for trigger, expected in (("manual", "manual"), ("auto", "automatic")):
                native = dict(hook_event_name="PreCompact", session_id="s", cwd="/work",
                              trigger=trigger, custom_instructions="private", transcript_path="private")
                with self.assertLogs(level="ERROR"):
                    self.assertEqual(await bridge.compact_callback(native, None, {}), {})
                first, second = bridge._transport.await_args_list[-2:]
                report = first.args[1]
                self.assertEqual(report, second.args[1])
                self.assertEqual(report["compaction"]["trigger"], expected)
                self.assertNotIn("private", json.dumps(report))
                ids.add(report["compaction"]["id"])
            self.assertEqual(len(ids), 2)

            bridge._transport.side_effect = asyncio.CancelledError
            with self.assertRaises(asyncio.CancelledError):
                await bridge.compact_callback(native, None, {})
            self.assertEqual(bridge._transport.await_count, 5)

    async def test_closing_fences_late_open_and_unconnected_stop_skips_killpg(self) -> None:
        with self.sdk_stubs() as Options:
            from aw_sdk_claude import ResidentClaude
            import aw_sdk_claude._native.aw_resident as resident

            with tempfile.TemporaryDirectory(prefix="aw-claude-guard-") as temporary:
                worker = ResidentClaude(endpoint=f"{temporary}/aw.sock", target="app")
                client = worker.create_client(Options(cwd=temporary))
                # Before super().connect(None) binds _query, bridge failure must not SIGKILL.
                with patch.object(resident, "fail_stop", side_effect=AssertionError("killpg")):
                    client._aw_bridge.scope_failed(RuntimeError("lease expired"))
                    await client._aw_bridge.stop_future
                self.assertTrue(client._aw_bridge.stopped)

                # An unconfirmed interrupt still permits a native disconnect.
                client._aw_task_started = True
                client._aw_query_finished = False
                client._aw_bridge.stop_future = None
                with (
                    patch("os.killpg") as kill,
                    patch.object(resident.ClaudeSDKClient, "disconnect", AsyncMock(), create=True) as disconnect,
                ):
                    with self.assertRaisesRegex(RuntimeError, "Not connected"):
                        await client._aw_bridge.stop_task()
                    await client.disconnect()
                    disconnect.assert_awaited_once()
                    kill.assert_not_called()

                # A client created before close() is still fenced before opening an Admission.
                late = worker.create_client(Options(cwd=temporary))
                await worker.close()
                with self.assertRaisesRegex(RuntimeError, "Claude worker is closed"):
                    await late._aw_bridge.scope.open(temporary, {})

    async def test_resident_disconnect_isolates_cleanup_failures(self) -> None:
        with self.sdk_stubs() as Options:
            import aw_sdk_claude._native.aw_resident as resident

            async def connected() -> resident.ManagedClient:
                scope = SimpleNamespace(open=AsyncMock(), acknowledge=AsyncMock(),
                                        check=lambda: None, close=AsyncMock(), release=AsyncMock())
                client = resident.ManagedClient(
                    Options(), scope_factory=lambda install: scope, model_transport="direct"
                )
                client._custom_transport = SimpleNamespace(model_environment=AsyncMock(return_value={}))
                await client.connect()
                return client

            sdk = resident.ClaudeSDKClient
            with (
                patch.object(sdk, "connect", AsyncMock(), create=True),
                patch.object(sdk, "query", AsyncMock(), create=True) as query,
                patch.object(sdk, "disconnect", AsyncMock(), create=True) as disconnect,
                patch("os.killpg") as kill,
            ):
                for fault in ("stop", "managed-stop", "session", "close", "release",
                              "disconnect", "relay", "drain", "managed", "finish", "pending"):
                    with self.subTest(fault=fault), patch.object(resident, "_poisoned", False):
                        client = await connected()
                        bridge = client._aw_bridge
                        client._aw_cooperative = fault not in ("release", "managed", "managed-stop", "finish", "pending")
                        client._aw_observe_sessions = True
                        client._aw_relay = SimpleNamespace(close=AsyncMock())
                        bridge.session_disconnected = AsyncMock()
                        ledger = bridge.invocations
                        ledger.drain = AsyncMock(wraps=ledger.drain)
                        disconnect.reset_mock(side_effect=True)
                        kill.reset_mock()
                        if fault in ("finish", "pending"):
                            await client.query("active")
                            client.interrupt = AsyncMock()
                            server = SimpleNamespace(release=Mock())
                            client._aw_mcp = [server]
                            bridge.scope.invocation_limit = 1
                            bridge.scope.register = AsyncMock()
                            bridge.scope.finish = AsyncMock(side_effect=RuntimeError)
                            payload = {"hook_event_name": "PreToolUse", "tool_use_id": "tool",
                                       "tool_name": "Bash", "tool_input": {}}
                            call = await ledger.native_dispatch_id("tool", {"subtype": "hook_callback", "input": payload})
                            ledger.reserve("request", call, "before")
                            if fault == "finish":
                                ledger.cancel("request")
                                self.assertFalse(ledger.pending)
                        elif fault in ("stop", "managed-stop"):
                            await client.query("active")
                        else:
                            operation = {
                                "session": bridge.session_disconnected,
                                "close": bridge.scope.close,
                                "release": bridge.scope.release,
                                "disconnect": disconnect,
                                "relay": client._aw_relay.close,
                                "drain": bridge.invocations.drain,
                                "managed": disconnect,
                            }[fault]
                            operation.side_effect = TimeoutError(fault)
                        if fault == "pending":
                            with self.assertRaises(TimeoutError):
                                await client.disconnect()
                            bridge.scope.finish.assert_not_awaited()
                        elif fault == "finish":
                            with patch("sys.stderr", StringIO()) as log:
                                await client.disconnect()
                            self.assertIn("AW scope cleanup failed:", log.getvalue())
                            bridge.scope.finish.assert_awaited_once_with(1, call)
                            self.assertFalse(ledger.active or ledger.native_ids or ledger.running or ledger.closing)
                        elif fault in ("disconnect", "relay", "drain", "managed"):
                            bridge.scope.close.side_effect = RuntimeError("secondary failure")
                            with self.assertRaisesRegex(TimeoutError, fault):
                                await client.disconnect()
                        else:
                            await client.disconnect()
                            bridge.session_disconnected.assert_awaited_once()
                        disconnect.assert_awaited_once()
                        client._aw_relay.close.assert_awaited_once()
                        bridge.invocations.drain.assert_awaited_once()
                        bridge.scope.close.assert_awaited_once()
                        if fault in ("finish", "pending"):
                            client.interrupt.assert_awaited_once()
                            server.release.assert_called_once()
                            bridge.scope.release.assert_not_awaited()
                        if fault in ("managed", "pending"):
                            kill.assert_called_once_with(os.getpgrp(), resident.signal.SIGKILL)
                            self.assertTrue(resident._poisoned)
                            continue
                        if fault in ("release", "managed-stop"):
                            bridge.scope.release.assert_awaited_once()
                        kill.assert_not_called()
                        self.assertFalse(resident._poisoned)
                        self.assertNotIn(client, resident._active)
                        await client.disconnect()
                        with self.assertRaisesRegex(RuntimeError, "cannot reconnect"):
                            await client.connect()
                        disconnect.reset_mock(side_effect=True)
                        following = await connected()
                        await following.query("next")
                        query.assert_awaited_with("next", "default")
                        await following._aw_complete()
                        await following.disconnect()

    async def test_cooperative_response_timeout_fences_only_the_client(self) -> None:
        with self.sdk_stubs() as Options, patch("os.killpg") as kill:
            from aw_sdk_claude import ResidentClaude

            worker = ResidentClaude(endpoint="/tmp/aw-response.sock", target="app")
            client = worker.create_client(Options())
            client._aw_task_started = True
            bridge = client._aw_bridge
            bridge.stop = AsyncMock()
            bridge.invocations.pending["callback"] = object()
            bridge.invocations.drain = AsyncMock(side_effect=TimeoutError("callback"))
            with self.assertRaisesRegex(TimeoutError, "callback"):
                await client._aw_complete()
            bridge.stop.assert_awaited_once()
            self.assertTrue(bridge.failure)
            kill.assert_not_called()

    async def test_disconnect_preserves_caller_cancellation_after_interrupt(self) -> None:
        with self.sdk_stubs() as Options, patch("os.killpg") as kill:
            from aw_sdk_claude import ResidentClaude
            from claude_agent_sdk import ClaudeSDKClient

            worker = ResidentClaude(endpoint="/tmp/aw-cancel.sock", target="app")
            client = worker.create_client(Options())
            client._aw_task_started = True
            entered = asyncio.Event()
            release = asyncio.Event()

            async def interrupt() -> None:
                entered.set()
                await release.wait()

            client._aw_bridge.stop = interrupt
            with patch.object(ClaudeSDKClient, "disconnect", AsyncMock(), create=True) as disconnect:
                async with asyncio.timeout(2):
                    task = asyncio.create_task(client.disconnect())
                    await entered.wait()
                    task.cancel()
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                disconnect.assert_awaited_once()
            self.assertFalse(client._aw_live)
            kill.assert_not_called()

    async def test_native_callback_failure_boundaries(self) -> None:
        with self.sdk_stubs():
            from aw_sdk_claude._native.aw_resident import ResidentBridge
            from aw_sdk_claude._native.aw_sdk_scope import SdkScope

            for event, fault_at, code in (
                ("PreToolUse", "step", "sdk_provider_check_failed"),
                ("PreToolUse", "step", "sdk_step_failed"),
                ("PreToolUse", "step", "ECONNRESET"),
                ("PreToolUse", "step", "scope_closing"),
                ("PreToolUse", "close", "hook_close_timeout"),
                ("PreToolUse", "validate", "scope_closing"),
                ("PreToolUse", "finish", "invocation_retired_or_unknown"),
                ("PostToolUse", "step", "sdk_step_failed"),
            ):
                with self.subTest(event=event, fault_at=fault_at, code=code):
                    scope = SdkScope(None, 1000, None)
                    scope.handle = {"binding": {"instance_id": "scope"}}
                    task = AsyncMock()
                    scope.admission = SimpleNamespace(task=task)
                    scope.watch = SimpleNamespace(check=lambda: None, validate=AsyncMock())
                    bridge = ResidentBridge(os.getpgrp(), scope)
                    bridge.stop = AsyncMock()
                    before = event == "PreToolUse"
                    hook = {"event": "tool.before" if before else "tool.after", "step": "check",
                            "on_error": "block" if before else "report",
                            "budget_ms": 1000, "replace_result": False}
                    bridge.set_routes([hook])
                    payload = {"hook_event_name": event, "tool_use_id": "call", "tool_name": "Bash",
                               "tool_input": {"command": "pwd"}}
                    error = AwError(code, unavailable=code == "ECONNRESET")
                    step_error = error if fault_at == "step" else AwError("sdk_provider_check_failed")
                    task._invoke_step.side_effect = task.invoke_native.side_effect = step_error
                    bridge.invocations.claim = lambda *_: object()
                    bridge.invocations.finish = AsyncMock()
                    if fault_at == "close":
                        task.close_event.side_effect = error
                    elif fault_at == "validate":
                        scope.watch.validate.side_effect = [None, error]
                    elif fault_at == "finish":
                        bridge.invocations.finish.side_effect = error

                    reply = await bridge.callback(payload, "call", {})
                    recover = before and fault_at == "step" and code == "sdk_provider_check_failed"
                    self.assertEqual(bridge.stopped, not recover)
                    if recover:
                        self.assertEqual(reply["hookSpecificOutput"]["permissionDecision"], "deny")
                        self.assertNotIn("stopReason", reply)
                        task.close_event.assert_awaited_once_with(hook, payload)
                        bridge.invocations.finish.assert_awaited_once()
                    else:
                        self.assertFalse(reply["continue_"])
                        bridge.stop.assert_awaited_once()

    async def test_pretool_wire_reply_requires_a_verified_decision(self) -> None:
        with self.sdk_stubs():
            from aw_sdk_claude._native.aw_resident import ResidentBridge
            from aw_sdk_claude._native.aw_sdk_scope import SdkScope

            hook = {"event": "tool.before", "step": "check", "on_error": "block",
                    "budget_ms": 1000, "replace_result": False}
            payload = {"hook_event_name": "PreToolUse", "tool_use_id": "call",
                       "tool_name": "Bash", "tool_input": {"command": "pwd"}}
            for code, output in ((0, b"{"), (0, b'{"hookSpecificOutput":[]}'),
                                 (2, b'{'), (2, b'{}'), (2, b'"policy veto"')):
                with self.subTest(code=code, output=output):
                    scope = SdkScope(None, 1000, None)
                    scope.handle = {"binding": {"instance_id": "scope"}}
                    scope.watch = SimpleNamespace(check=lambda: None, validate=AsyncMock())
                    scope.admission = SimpleNamespace(task=AsyncMock())
                    scope.admission.task._invoke_step.return_value = code, output, b""
                    bridge = ResidentBridge(os.getpgrp(), scope)
                    bridge.set_routes([hook])
                    bridge.stop = AsyncMock()
                    bridge.invocations.claim = lambda *_: object()
                    bridge.invocations.finish = AsyncMock()

                    reply = await bridge.callback(payload, "call", {})
                    denial = reply["hookSpecificOutput"]
                    self.assertEqual(denial["permissionDecision"], "deny")
                    if output == b'"policy veto"':
                        self.assertEqual(denial["permissionDecisionReason"], "policy veto")
                        self.assertNotIn("stopReason", reply)
                        bridge.invocations.finish.assert_awaited_once()
                        bridge.stop.assert_not_awaited()
                    else:
                        self.assertFalse(reply["continue_"])
                        self.assertTrue(bridge.stopped)
                        bridge.stop.assert_awaited_once()
                        bridge.invocations.finish.assert_not_awaited()

    async def test_submission_keeps_ownership_of_its_failed_step(self) -> None:
        with self.sdk_stubs():
            from aw_sdk_claude._native.aw_sdk_scope import SdkScope

            scope = SdkScope(None, 1000, None)
            scope.handle = {"binding": {"instance_id": "scope"}}
            task = AsyncMock()
            scope.admission = SimpleNamespace(task=task)
            scope.watch = SimpleNamespace(check=lambda: None, validate=AsyncMock())
            task._invoke_step.side_effect = AwError("sdk_step_failed")
            with self.assertRaisesRegex(AwError, "sdk_step_failed"):
                await scope.invoke({"event": "input.submit", "on_error": "block"}, {})
            task.close_event.assert_not_awaited()
            task.abort_event.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
