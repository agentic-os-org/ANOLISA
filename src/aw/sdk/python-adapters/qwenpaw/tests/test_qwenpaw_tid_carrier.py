"""Installed QwenPaw plugin, real AW service/Provider and native Toolkit contract."""

import asyncio
import errno
from functools import wraps
import json
import mmap
import os
from pathlib import Path
import struct
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from aw_sdk import AwError, Instance, Task
from aw_sdk.client import rpc
from aw_sdk.tid_carrier import SessionSlotResolver, TidCarrier, SLOTS, STRIDE


class Attribution(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(
        os.environ.get("AW_TID_NATIVE_TEST"), "requires AW binaries and AgentScope"
    )
    async def test_provider_session_start_to_toolkit(self):
        from agentscope.message import ToolCallBlock
        from agentscope.state import AgentState
        from agentscope.tool import FunctionTool, Toolkit
        from qwenpaw.governance.tool_adapter import PolicyGuardedTool
        from qwenpaw.utils.io_utils import run_sync_io
        from qwenpaw.plugins.api import PluginApi
        from qwenpaw.plugins.registry import PluginRegistry
        from aw_sdk_qwenpaw import AfterOnlyPlugin, QwenPawPlugin

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state_dir = root / "state"
        state_dir.mkdir(mode=0o700)
        endpoint = state_dir / "aw.sock"
        registry = root / "sessions"
        table = root / "table"
        table.write_bytes(bytes(SLOTS * STRIDE))
        table.chmod(0o600)
        with table.open("rb") as file:
            view = self.enterContext(
                mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ)
            )
        config = root / "aw.yaml"
        provider = [
            os.environ["AW_TID_TEST_PROVIDER"],
            "--transport",
            "daemon",
            "--socket",
            str(root / "unused.sock"),
        ]
        notify = bool(os.environ.get("AW_TID_TEST_NOTIFY"))
        attempts = []
        if notify:
            drop_next = False
            # The testing-feature Provider checks the fixture daemon's effective UID.
            provider = [
                "/usr/bin/env",
                f"AW_SEC_CORE_TEST_DAEMON_UID={os.getuid()}",
                *provider,
            ]

            async def daemon(reader, writer):
                nonlocal drop_next
                try:
                    params = json.loads(await reader.readline())["params"]
                    attempts.append(params)
                    if drop_next:
                        drop_next = False
                    else:
                        writer.write(b'{"requestId":"ack","result":{}}\n')
                        await writer.drain()
                finally:
                    writer.close()
                    await writer.wait_closed()

            server = await asyncio.start_unix_server(daemon, root / "unused.sock")
            await self.enterAsyncContext(server)
        observer = observer_step = ""
        if notify:
            fixture = (
                Path(__file__).resolve().parents[4]
                / "crates/aw-cli/tests/fixtures/qwenpaw/resident_provider.py"
            )
            argv = ["/usr/bin/python3", str(fixture), str(root)]
            observer = f"""    journal:
      protocol: aw-provider/v1alpha2
      timeout_ms: 3000
      max_output_bytes: 8192
      transport: {{type: stdio, location: agent, argv: {json.dumps(argv)}}}
      config: {{}}
"""
            observer_step = "        - {id: observed, provider: journal, operation: record, effects: [observe], on_error: report}\n"
        config.write_text(f"""apiVersion: aw/v1alpha1
kind: AWConfiguration
metadata: {{name: session-binding}}
spec:
  daemon: {{startup: external, endpoint: auto, state_dir: {json.dumps(str(state_dir))}}}
  execution: {{guarantee: native_hook, default_event_budget_ms: 5000}}
  audit: {{enabled: true, payload: metadata_only}}
  agents: {{app: {{adapter: qwenpaw, argv: [/bin/true]}}}}
  providers:
{observer}    security:
      protocol: aw-provider/v1alpha2
      timeout_ms: 3000
      max_output_bytes: 8192
      transport: {{type: stdio, location: agent, argv: {json.dumps(provider)}}}
      config: {{version: 1, mode: observe, session: {{registry_path: {json.dumps(str(registry))}, notify_daemon: {json.dumps(notify)}}}}}
  events:
    session.start:
      enabled: true
      required: true
      steps:
{observer_step}        - {{id: bind, provider: security, operation: bind_session, effects: [observe], on_error: report}}
""")
        config.chmod(0o600)

        async def start_service():
            service = await asyncio.create_subprocess_exec(
                os.environ["AW_TEST_BINARY"], "service", "serve", "--config", str(config),
                "--state-dir", str(state_dir), cwd=root,
            )

            async def stop():
                if service.returncode is None:
                    service.terminate()
                    try:
                        await asyncio.wait_for(service.wait(), 5)
                    except TimeoutError:
                        service.kill()
                        await service.wait()

            self.addAsyncCleanup(stop)
            async with asyncio.timeout(10):
                while True:
                    self.assertIsNone(service.returncode)
                    try:
                        await rpc(str(endpoint), None, {"method": "status"}, 500)
                        return stop
                    except AwError as error:
                        if not error.unavailable:
                            raise
                    await asyncio.sleep(0.01)

        stop_original = await start_service()

        async def restart():
            await stop_original()
            await start_service()

        instance = Instance(
            endpoint=str(endpoint),
            target="app",
            availability="required",
            cwd=str(root),
            capabilities={
                "adapter": "qwenpaw",
                "version": "installed-native-hooks/v1",
                "entrypoint": "app",
                "events": {"session.start": ["observe"]},
            },
            install=lambda routes: plugin.ready(routes),
        )
        self.addAsyncCleanup(instance.close)
        carrier = TidCarrier.from_mmap_file(
            table, SessionSlotResolver(registry), translate_eperm=True
        )
        self.addCleanup(carrier.close)
        plugin = QwenPawPlugin(instance, tid_carrier=carrier)
        plugins = PluginRegistry()
        plugin_id = uuid4().hex
        api = PluginApi(plugin_id, {})
        api.set_registry(plugins)
        self.addCleanup(plugins.unregister_plugin, plugin_id)
        plugin.register(api)
        tools_factory, reply_factory = [
            r.factory
            for r in plugins.get_middleware_factories()
            if r.plugin_id == plugin_id
        ]
        close_carrier = next(
            h.callback
            for h in plugins.get_shutdown_hooks()
            if h.plugin_id == plugin_id and h.hook_name == "aw-tid-close"
        )
        self.addAsyncCleanup(close_carrier)
        self.assertTrue(await instance.connect())

        def state():
            tid = threading.get_native_id()
            owner, value = struct.unpack_from("=QQ", view, (tid % SLOTS) * STRIDE)
            if value:
                self.assertEqual(owner, (os.getpid() << 32) | tid)
            return value

        async def read_slot(deny: bool = False) -> str:
            """Read the current tool's state on the event loop and in a worker."""
            value = state()
            await asyncio.sleep(0)
            self.assertEqual(value, await run_sync_io(state))
            if deny:
                raise PermissionError(errno.EPERM, "fixture")
            return str(value)

        class UnknownDispatch(FunctionTool):
            async def __call__(self, **kwargs):
                raise AssertionError("unsupported dispatch ran")

        async def custom() -> str:
            """A tool with an unsupported dispatch method."""
            return ""

        tool = PolicyGuardedTool(read_slot)
        toolkit = Toolkit(tools=[tool, UnknownDispatch(custom)])

        async def reply(session, deny=False, name=tool.name):
            agent = SimpleNamespace(
                toolkit=toolkit, state=AgentState(session_id=session)
            )
            agent.state.tool_context.activated_groups.append("basic")
            native = reply_factory(None, None)
            attributed = tools_factory(None, None)
            call = ToolCallBlock(
                id=uuid4().hex, name=name, input=json.dumps({"deny": deny})
            )

            async def execute(tool_call):
                async for chunk in toolkit.call_tool(tool_call, agent.state):
                    self.assertEqual(state(), 0)
                    yield chunk

            def native_act(**kwargs):
                return native.on_acting(agent, kwargs, execute)

            async def next_reply():
                async for chunk in attributed.on_acting(
                    agent, {"tool_call": call}, native_act
                ):
                    yield chunk

            chunks = [v async for v in native.on_reply(agent, {}, next_reply)]
            return chunks[-1].content[0].text

        sessions = ("one", "one", "two")
        results = await asyncio.wait_for(
            asyncio.gather(*(reply(s) for s in sessions)), 10
        )
        results = [int(value) for value in results]
        with self.assertRaisesRegex(AwError, "tid_carrier_unsupported_tool"):
            await reply("one", name="custom")
        self.assertIn("tid_carrier_policy_denied", await reply("one", deny=True))

        def root_id():
            return instance.connection["handle"]["binding"]["instance_id"]

        def entry(session):
            rows = json.loads(registry.read_text())["sessions"]
            return rows[f"{root_id()}\0{session}"]

        entries = {session: entry(session) for session in set(sessions)}
        self.assertEqual(set(results), {(slot << 32) | 1 for slot in (1, 2)})
        for result, session in zip(results, sessions):
            self.assertEqual(entries[session]["instance_id"], root_id())
            self.assertEqual(result >> 32, entries[session]["slot"])
            self.assertEqual(entries[session]["cwd"], str(root))
            self.assertEqual(entries[session]["adapter"], "qwenpaw")
            self.assertTrue(entries[session]["session_epoch"])
        self.assertEqual(state(), 0)
        # Lose the callback reply after the real Provider has committed the row.
        invoke = Task.invoke_native
        recorded = []

        async def lose_reply(task, hook, payload):
            result = await invoke(task, hook, payload)
            if hook["event"] != "session.start" or hook["step"] != "bind":
                return result
            owner = task.connection["handle"]["binding"]["instance_id"]
            recorded.append((owner, payload["session_binding_epoch"]))
            if len(recorded) == 1:
                raise TimeoutError()
            return result

        with patch.object(Task, "invoke_native", lose_reply):
            with self.assertRaises(TimeoutError):
                await reply("lost-reply")
            row = entry("lost-reply")
            self.assertTrue(row["active"])
            self.assertEqual(int(await reply("lost-reply")) >> 32, row["slot"])
        self.assertEqual(recorded, [(row["instance_id"], row["session_epoch"])] * 2)
        self.assertFalse(instance.tasks)

        if notify:
            # The daemon identifies sessions by binding generation.
            start = len(attempts)
            drop_next = True
            with self.assertRaises(AwError):
                await reply("pending-retry")
            row = entry("pending-retry")
            self.assertTrue(row["pending"])
            self.assertFalse(row["active"])
            self.assertEqual(int(await reply("pending-retry")) >> 32, row["slot"])
            sent = attempts[start:]
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0]["binding"]["slot"], row["slot"])
            self.assertTrue(sent[0]["session_id"])
            self.assertNotEqual(sent[0]["session_id"], "pending-retry")
            self.assertEqual(sent[0], sent[1])
            observations = [
                json.loads(line)["session_id"]
                for line in (root / "provider-events.jsonl").read_text().splitlines()
            ]
            for session in ("lost-reply", "pending-retry"):
                self.assertEqual(observations.count(session), 1)
            self.assertFalse(instance.tasks)

        # An application may decorate a dynamically registered tool between lookups.
        prior = tool._func
        observed = []

        @wraps(prior)
        async def decorated(*args, **kwargs):
            observed.append(state())
            result = await prior(*args, **kwargs)
            observed.append(state())
            return result

        tool._func = decorated
        expected = (entries["one"]["slot"] << 32) | 1
        self.assertEqual(int(await reply("one")), expected)
        self.assertEqual(observed, [expected, expected])
        self.assertIs(tool._func.__wrapped__, decorated)

        original_key = f"{root_id()}\0one"
        await instance.detach_control()
        self.assertTrue(await instance.connect())
        self.assertNotEqual(root_id(), entries["one"]["instance_id"])
        rebound = int(await reply("one")) >> 32
        self.assertEqual(rebound, entry("one")["slot"])
        self.assertNotEqual(rebound, entries["one"]["slot"])
        self.assertEqual(int(await reply("one")) >> 32, rebound)
        rows = json.loads(registry.read_text())["sessions"]
        self.assertEqual(rows[original_key], entries["one"])
        with self.assertRaisesRegex(AwError, "tid_carrier_session_unbound"):
            carrier.resolver.resolve("one")

        # A conflicting epoch within this registration must still be rejected.
        def reserve_conflict():
            data = json.loads(registry.read_text())
            key = f"{root_id()}\0conflict"
            self.assertNotIn(key, data["sessions"])
            data["sessions"][key] = dict(
                entries["one"], instance_id=root_id(), slot=data["next_slot"]
            )
            data["next_slot"] += 1
            registry.write_text(json.dumps(data))
            return registry.read_bytes()

        snapshot = reserve_conflict()
        for _ in range(2):
            with self.assertRaisesRegex(AwError, "tid_carrier_binding_mismatch"):
                await reply("conflict")
        self.assertEqual(registry.read_bytes(), snapshot)
        await instance.detach_control()
        for lose_reply, restart_service in ((False, None), (True, None), (True, restart)):
            with self.subTest(lost_reply=lose_reply, restart=bool(restart_service)):
                self.assertTrue(await instance.connect())
                snapshot = reserve_conflict()
                await self._check_rejected_release_retry(
                    instance, reply, lose_reply, restart_service
                )
                self.assertEqual(registry.read_bytes(), snapshot)
        await instance.close()
        self.assertEqual(registry.read_bytes(), snapshot)
        self.assertEqual(state(), 0)
        await close_carrier()
        self.assertIs(tool._func, decorated)

        self.assertEqual(int(await tool._func()), 0)
        self.assertEqual(observed[-2:], [0, 0])
        tool._func = read_slot

        # The after-only profile can resolve a unique session without a root ID.
        with patch.dict(
            os.environ,
            {
                "AW_TID_CARRIER_MAP": "file:" + str(table),
                "AW_TID_SESSION_REGISTRY": str(registry),
            },
        ):
            after = AfterOnlyPlugin(endpoint=str(endpoint), target="app")
        self.addAsyncCleanup(after.instance.close)
        after_id = uuid4().hex
        after_api = PluginApi(after_id, {})
        after_api.set_registry(plugins)
        self.addCleanup(plugins.unregister_plugin, after_id)
        with patch("aw_sdk_qwenpaw._native.aw_native.install_guard"):
            after.register(after_api)
        factory = [
            r.factory
            for r in plugins.get_middleware_factories()
            if r.plugin_id == after_id
        ][-1]
        middleware = factory(SimpleNamespace(workspace_dir=root), None)
        close_after = next(
            h.callback
            for h in plugins.get_shutdown_hooks()
            if h.plugin_id == after_id and h.hook_name == "aw-tid-close"
        )
        self.addAsyncCleanup(close_after)
        agent = SimpleNamespace(state=AgentState(session_id="two"), toolkit=toolkit)
        agent.state.tool_context.activated_groups.append("basic")
        call = ToolCallBlock(id=uuid4().hex, name=tool.name, input="{}")
        original_call = tool.call
        override_states = []

        async def override(**kwargs):
            override_states.append(state())
            await asyncio.sleep(0)
            return await original_call(**kwargs)

        tool.call = override
        from aw_sdk_qwenpaw._native.aw_native import bind_toolkit

        agent._acting_middlewares = [middleware]
        bind_toolkit(agent)
        stream = middleware.on_acting(
            agent,
            {"tool_call": call},
            lambda tool_call: toolkit.call_tool(tool_call, agent.state),
        )
        chunks = [v async for v in stream]
        self.assertEqual(int(chunks[-1].content[0].text) >> 32, entries["two"]["slot"])
        self.assertEqual(override_states, [(entries["two"]["slot"] << 32) | 1])
        self.assertIs(tool._func, read_slot)

        toolkit.call_tool = lambda *args: None
        with self.assertRaisesRegex(AwError, "unsupported_toolkit"):
            middleware.bindings.bind(toolkit)
        await close_after()
        self.assertIs(tool.call, override)
        self.assertEqual(state(), 0)

    async def _check_rejected_release_retry(self, instance, reply, lose_reply, restart):
        binds = []
        releases = []

        async def timeout_once(endpoint, identity, operation, timeout_ms):
            scope = operation.get("instance_id")
            if (
                operation["method"] == "sdk_callback"
                and operation["step_id"] == "bind"
                and not operation["close"]
            ):
                binds.append(scope)
            if operation["method"] == "release_instance" and scope in binds:
                releases.append(scope)
                if len(releases) == 1:
                    if not lose_reply:
                        raise AwError("ETIMEDOUT", unavailable=True)
                    read = asyncio.StreamReader.readexactly

                    async def drop_release_reply(reader, size):
                        data = await read(reader, size)
                        if size != 4:
                            response = json.loads(data)
                            self.assertEqual(response["identity"], identity)
                            self.assertIs(response["result"]["released"], True)
                            raise TimeoutError
                        return data

                    with patch.object(asyncio.StreamReader, "readexactly", drop_release_reply):
                        return await rpc(endpoint, identity, operation, timeout_ms)
                if lose_reply:
                    expected = "stale_service" if restart else "unknown_instance"
                    with self.assertRaisesRegex(AwError, f"^{expected}$") as caught:
                        await rpc(endpoint, identity, operation, timeout_ms)
                    raise caught.exception
            return await rpc(endpoint, identity, operation, timeout_ms)

        with patch("aw_sdk.client.rpc", timeout_once):
            with self.assertRaisesRegex(AwError, "ETIMEDOUT"):
                await reply("conflict")
            with self.assertRaisesRegex(AwError, "sdk_control_busy"):
                await instance.detach_control()
            if restart:
                old_scope, = instance.tasks
                generation = old_scope.connection["identity"]["generation"]
                await restart()
                with self.assertRaisesRegex(AwError, "^stale_service$"):
                    await old_scope.close()
                self.assertIsNone(old_scope.connection_error)
                self.assertFalse(old_scope.fallback)
                with self.assertRaises(AwError) as lost:
                    await old_scope.call({"method": "status"})
                self.assertTrue(lost.exception.unavailable)
                saved = old_scope.connection_error
                self.assertIsNot(saved, lost.exception)
                self.assertEqual(saved.code, lost.exception.code)
                self.assertTrue(saved.unavailable)
                self.assertIsNone(saved.__traceback__)
                self.assertTrue(await instance.connect())
                self.assertNotEqual(instance.connection["identity"]["generation"], generation)
                await old_scope.close()
                self.assertTrue(old_scope.closed)
            else:
                with self.assertRaisesRegex(AwError, "tid_carrier_binding_mismatch"):
                    await reply("conflict")
            self.assertEqual(len(binds), 1)
            self.assertEqual(releases, [binds[0]] * (3 if restart else 2))
            self.assertFalse(instance.tasks)
            await instance.detach_control()
