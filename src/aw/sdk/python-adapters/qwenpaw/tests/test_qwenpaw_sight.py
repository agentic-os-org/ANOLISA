"""Verify v3 tool publication through an independent mapping of a file fixture."""

import asyncio
import gc
import hashlib
import json
import mmap
import os
import struct
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aw_sdk import AwError, Instance, Task
from aw_sdk.sight_session_writer import SightSessionWriter
from aw_sdk_qwenpaw.sight import SightCarrier


class _MappedCase(unittest.IsolatedAsyncioTestCase):
    def attach(self, aw_id):
        table = self.enterContext(tempfile.TemporaryFile())
        table.truncate(1024 * 64)
        self.view = self.enterContext(
            mmap.mmap(table.fileno(), 0, access=mmap.ACCESS_READ)
        )
        registration = "00000000-0000-4000-8000-000000000010"
        status = {
            "registration_id": registration,
            "instance_key": "00000000-0000-4000-8000-000000000020",
            "coverage_ready": False,
            "carrier_abi": 3,
        }
        # Exercise only the private file fixture on non-x86 test hosts.
        with patch(
            "aw_sdk.sight_session_writer.platform.machine", return_value="x86_64"
        ):
            self.writer = SightSessionWriter(
                table.fileno(),
                [3, 1024, 64, status],
                registration_id=registration,
                aw_instance_id=aw_id,
                test_file=True,
            )
        self.addCleanup(self.writer.close)
        self.carrier.attach(self.writer)

    def check(self, key=None):
        tid = threading.get_native_id()
        seq, owner, digest, role, active, reserved = struct.unpack_from(
            "=QQ32sIIQ", self.view, (tid % 1024) * 64
        )
        self.assertEqual(seq % 2, 0)
        if key is None:
            self.assertEqual(
                (owner, digest, role, active, reserved), (0, bytes(32), 0, 0, 0)
            )
        else:
            self.assertGreater(seq, 0)
            self.assertEqual(owner, os.getpid() << 32 | tid)
            self.assertEqual((role, active, reserved), (1, 1, 0))
            expected = hashlib.sha256(b"agentsight/session-carrier/v3\0" + key.encode())
            self.assertEqual(digest, expected.digest())


class _SightCase(_MappedCase):
    def setUp(self):
        self.instance = Instance(
            endpoint="unused",
            target="app",
            capabilities={"adapter": "qwenpaw", "events": {}},
            availability="required",
            install=lambda _: True,
        )
        self.instance.connection = {
            "identity": {},
            "handle": {"binding": {"instance_id": "root"}},
        }
        self.instance.state = "ready"
        self.carrier = SightCarrier()
        self.addCleanup(self.carrier.close)
        self.attach("root")

    def task(self):
        task = Task(self.instance, self.instance.connection)
        task.binding = {"instance_id": "scope"}
        task._acknowledged = True
        self.instance.tasks.add(task)
        return task

    def bind(self, session="one"):
        return self.carrier.bind_request(
            session, adapter="qwenpaw", binding_id="app", cwd=self.instance.cwd
        )


class SightTests(_SightCase):
    async def test_bound_callbacks_and_workers(self):
        carrier = self.carrier
        carrier.install_executor()
        pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        loop = asyncio.get_running_loop()

        @carrier.wrap
        async def run(key):
            self.check(key)
            await asyncio.sleep(0)
            self.check(key)
            await asyncio.to_thread(self.check, key)
            await loop.run_in_executor(pool, self.check, key)
            await asyncio.wrap_future(pool.submit(carrier.capture(self.check), key))
            await asyncio.wrap_future(pool.submit(self.check))
            ready = loop.create_future()

            def done():
                self.check(key)
                ready.set_result(None)

            loop.call_soon(carrier.capture(done))
            await asyncio.wait_for(ready, 2)

            async def child():
                self.check(key)
                await asyncio.sleep(0)
                self.check(key)

            await loop.create_task(child())
            self.check(key)
            return [carrier.capture(self.check)]

        async def dispatch(key):
            with carrier.request("one", key):
                carrier._attach("one", self.task())
                with self.bind()():
                    (delayed,) = await run(key)
                    self.check()
            with self.assertRaisesRegex(AwError, "unacknowledged"):
                delayed()
            self.check()

        await asyncio.wait_for(asyncio.gather(dispatch("a"), dispatch("a ")), 5)
        self.check()

    async def test_denials_and_cleanup(self):
        carrier = self.carrier
        with self.assertRaisesRegex(AwError, "binding_mismatch"):
            self.bind()
        with self.assertRaisesRegex(AwError, "binding_mismatch"):
            with carrier.request("one", " "):
                self.fail()
        with carrier.request("one", "a"):
            with self.assertRaisesRegex(AwError, "unacknowledged"):
                self.bind()
            with self.assertRaisesRegex(AwError, "binding_mismatch"):
                carrier._attach("other", self.task())
            task = self.task()
            carrier._attach("one", task)
            with self.assertRaisesRegex(AwError, "binding_mismatch"):
                carrier._attach("one", self.task())
            with self.assertRaisesRegex(AwError, "busy"):
                carrier.close()
            with self.bind()():
                with self.assertRaisesRegex(ValueError, "failure"):
                    carrier.wrap(self.fail_tool)()
                self.check()

                @carrier.wrap
                async def stale():
                    self.check("a")
                    task.binding = {"instance_id": "replacement"}
                    await asyncio.sleep(0)
                    self.fail("stale task resumed")

                with self.assertRaisesRegex(AwError, "unacknowledged"):
                    await stale()
                self.check()

    def fail_tool(self):
        self.check("a")
        raise ValueError("failure")

    async def test_deferred_admission_and_stream_close(self):
        carrier = self.carrier
        scope = SimpleNamespace(task=None)
        closed = []

        @carrier.wrap
        async def stream():
            try:
                self.check("a")
                yield "item"
            finally:
                await asyncio.sleep(0)
                self.check("a")
                closed.append(True)

        with carrier.request("one", "a"):
            carrier._attach("one", scope)
            with self.bind()():
                with self.assertRaisesRegex(AwError, "unacknowledged"):
                    carrier.wrap(self.fail)()
                scope.task = self.task()
                result = stream()
                self.assertEqual(await anext(result), "item")
                self.check()
                await result.aclose()
                self.check()
                self.assertEqual(closed, [True])

    async def test_publication_failure_stops_dispatch(self):
        carrier = self.carrier
        publish = self.writer._publish
        with carrier.request("one", "a"):
            carrier._attach("one", self.task())
            with self.bind()():
                run = carrier.wrap(self.fail)
                with patch.object(self.writer, "_publish", return_value=False):
                    with self.assertRaisesRegex(AwError, "publication_failed"):
                        run("failed entry executed")
                self.check()
                cleared = False

                def lose_clear(marker, **options):
                    nonlocal cleared
                    if marker is None and not cleared:
                        cleared = True
                        return False
                    return publish(marker, **options)

                with patch.object(self.writer, "_publish", side_effect=lose_clear):
                    with self.assertRaisesRegex(AwError, "publication_failed"):
                        carrier.wrap(self.check)("a")
                self.check()
                with self.assertRaisesRegex(AwError, "publication_failed"):
                    run("failed worker reused")

    async def test_scope_loss_drains_the_original_tool_before_releasing_the_error(self):
        carrier = self.carrier
        events = []
        task = self.task()
        task.watch = SimpleNamespace(error=None, closed=False)

        @carrier.wrap
        async def suspended():
            try:
                self.check("a")
                events.append("start")
                task.watch.error = AwError("ETIMEDOUT")
                await asyncio.sleep(0)
                self.fail("resumed without a Scope")
            except Exception:
                self.fail("ordinary error handling resumed without a Scope")
            finally:
                self.check("a")
                events.append("cleanup")
                await asyncio.sleep(0)
                self.check("a")
                with self.assertRaisesRegex(AwError, "unacknowledged"):
                    carrier.wrap(self.fail)()
                events.append("end")

        errors = []
        with carrier.request("one", "a"):
            carrier._attach("one", task)
            with self.bind()():
                try:
                    await suspended()
                except AwError as error:
                    self.assertEqual(error.code, "tid_carrier_session_unacknowledged")
                    errors.append(error)
        self.check()
        self.assertEqual(len(errors), 1)
        self.assertEqual(events, ["start", "cleanup", "end"])
        with carrier.request("two", "b"):
            carrier._attach("two", self.task())
            with self.bind("two")():

                def release():
                    self.check("b")
                    errors.clear()
                    gc.collect()
                    self.check("b")

                carrier.wrap(release)()
                self.check()
        self.assertEqual(events, ["start", "cleanup", "end"])

    async def test_scope_loss_preserves_cancellation_and_cleanup_errors(self):
        carrier = self.carrier
        task = self.task()
        events = []

        @carrier.wrap
        async def suspended(cancel):
            try:
                async with asyncio.TaskGroup():
                    task.closed = True
                    if cancel:
                        asyncio.current_task().cancel("caller")
                    await asyncio.sleep(0)
                    self.fail("resumed after Task closure")
            finally:
                self.check("a")
                await asyncio.sleep(0)
                self.check("a")
                events.append(cancel)
                if not cancel:
                    raise ValueError("cleanup failed")

        with carrier.request("one", "a"):
            carrier._attach("one", task)
            with self.bind()():
                with self.assertRaisesRegex(asyncio.CancelledError, "caller"):
                    await asyncio.create_task(suspended(True))
                self.check()
        with carrier.request("two", "a"):
            task = self.task()
            carrier._attach("two", task)
            with self.bind("two")():
                with self.assertRaisesRegex(ValueError, "cleanup failed"):
                    await suspended(False)
                self.check()
        self.assertEqual(events, [True, False])

    async def test_lost_scope_keeps_the_task_group_child_error(self):
        carrier = self.carrier
        carrier.install_executor()
        task = self.task()
        started = asyncio.Event()
        failure = ValueError("child cleanup")

        async def child():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                self.check("a")
                raise failure

        @carrier.wrap
        async def parent():
            async with asyncio.TaskGroup() as group:
                group.create_task(child())
                await started.wait()
                task.closed = True
                await asyncio.sleep(0)
                self.fail("stale parent resumed")

        with carrier.request("one", "a"):
            carrier._attach("one", task)
            with self.bind()():
                with self.assertRaises(ExceptionGroup) as caught:
                    await parent()
                self.assertEqual(caught.exception.exceptions, (failure,))
                self.check()

    async def test_close_after_scope_loss_only_attributes_cleanup(self):
        carrier = self.carrier
        task = self.task()
        closed = []

        @carrier.wrap
        def sync_stream():
            try:
                yield "first"
            finally:
                self.check("a")
                closed.append("sync")

        @carrier.wrap
        async def async_stream():
            try:
                yield "first"
            finally:
                self.check("a")
                await asyncio.sleep(0)
                self.check("a")
                with self.assertRaisesRegex(AwError, "unacknowledged"):
                    carrier.capture(self.fail)()
                closed.append("async")

        with carrier.request("one", "a"):
            carrier._attach("one", task)
            with self.bind()():
                sync, stream = sync_stream(), async_stream()
                self.assertEqual(next(sync), "first")
                self.assertEqual(await anext(stream), "first")
                task.closed = True
                sync.close()
                self.check()
                await stream.aclose()
                self.check()
                self.assertEqual(closed, ["sync", "async"])

    async def test_cancellation_and_nested_callbacks(self):
        carrier = self.carrier
        entered = asyncio.Event()

        @carrier.wrap
        async def blocked():
            try:
                entered.set()
                await asyncio.Event().wait()
            finally:
                self.check("a")

        with carrier.request("one", "a"):
            carrier._attach("one", self.task())
            with self.bind()():
                job = asyncio.create_task(blocked())
                await asyncio.wait_for(entered.wait(), 2)
                self.check()
                job.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await job
                self.check()
                callback = carrier.wrap(lambda: carrier.capture(self.check))()
                with carrier.request("two", "b"):
                    carrier._attach("two", self.task())
                    with self.bind("two")():

                        def nested():
                            self.check("b")
                            callback("a")
                            self.check("b")
                            with self.assertRaisesRegex(AwError, "slot_collision"):
                                self.writer(None)

                        carrier.wrap(nested)()
                self.check()


@unittest.skipUnless(os.environ.get("AW_TID_NATIVE_TEST"), "requires AW and QwenPaw")
class NativeSightTests(_MappedCase):
    async def test_installed_plugin_dispatch(self):
        await self.dispatch_loss("lost")

    async def test_installed_plugin_stream(self):
        await self.dispatch_loss("stream")

    async def dispatch_loss(self, scenario):
        from uuid import uuid4

        from agentscope.message import ToolCallBlock
        from agentscope.state import AgentState
        from agentscope.tool import Toolkit
        from qwenpaw.governance.tool_adapter import PolicyGuardedTool
        from qwenpaw.plugins.api import PluginApi
        from qwenpaw.plugins.registry import PluginRegistry
        from qwenpaw.utils.io_utils import run_sync_io

        from aw_sdk_qwenpaw import QwenPawPlugin

        from aw_sdk.client import rpc

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = root / "state"
        state.mkdir(mode=0o700)
        endpoint = str(state / "aw.sock")
        fixture = (
            Path(__file__).resolve().parents[4]
            / "crates/aw-cli/tests/fixtures/qwenpaw/resident_provider.py"
        )
        argv = ["/usr/bin/python3", str(fixture), str(root)]
        config = root / "aw.yaml"
        config.write_text(f"""apiVersion: aw/v1alpha1
kind: AWConfiguration
metadata: {{name: session-observer}}
spec:
  daemon: {{startup: external, endpoint: auto, state_dir: {json.dumps(str(state))}}}
  execution: {{guarantee: native_hook, default_event_budget_ms: 5000}}
  audit: {{enabled: true, payload: metadata_only}}
  agents: {{app: {{adapter: qwenpaw, argv: [/bin/true]}}}}
  providers:
    journal:
      protocol: aw-provider/v1alpha2
      timeout_ms: 3000
      max_output_bytes: 8192
      transport: {{type: stdio, location: agent, argv: {json.dumps(argv)}}}
      config: {{}}
  events:
    session.start:
      enabled: true
      required: true
      steps:
        - {{id: observed, provider: journal, operation: record, effects: [observe], on_error: report}}
""")
        config.chmod(0o600)
        service = await asyncio.create_subprocess_exec(
            os.environ["AW_TEST_BINARY"],
            "service",
            "serve",
            "--config",
            str(config),
            "--state-dir",
            str(state),
            cwd=root,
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
                    await rpc(endpoint, None, {"method": "status"}, 500)
                    break
                except AwError:
                    await asyncio.sleep(0.02)
        self.instance = Instance(
            endpoint=endpoint,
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
        self.addAsyncCleanup(self.instance.close)
        self.carrier = SightCarrier()
        plugin = QwenPawPlugin(self.instance, tid_carrier=self.carrier)
        registry = PluginRegistry()
        plugin_id = uuid4().hex
        api = PluginApi(plugin_id, {})
        api.set_registry(registry)
        self.addCleanup(registry.unregister_plugin, plugin_id)
        plugin.register(api)
        tools, replies = [
            entry.factory
            for entry in registry.get_middleware_factories()
            if entry.plugin_id == plugin_id
        ]
        close = next(
            h.callback
            for h in registry.get_shutdown_hooks()
            if h.plugin_id == plugin_id and h.hook_name == "aw-tid-close"
        )
        self.addAsyncCleanup(close)
        self.assertTrue(await self.instance.connect())
        self.attach(self.instance.connection["handle"]["binding"]["instance_id"])

        cleanup = []

        def disconnect():
            self.check("a")
            asyncio.get_running_loop().call_soon(
                self.instance.lost, self.instance.connection
            )

        async def finish():
            self.check("a")
            await asyncio.sleep(0)
            self.check("a")
            cleanup.append(scenario)

        async def stream():
            try:
                disconnect()
                yield "first"
                self.fail("stale stream resumed")
            finally:
                await finish()

        async def body(label: str) -> str:
            """Read the native marker on the worker and on the event loop."""
            if label == "stream":
                return stream()
            if label == "lost":
                try:
                    async with asyncio.TaskGroup():
                        disconnect()
                        await asyncio.sleep(0)
                        self.fail("stale tool resumed")
                finally:
                    await finish()
            key = {"one": "a", "two": "a "}[label]
            self.check(key)
            await run_sync_io(self.check, key)
            self.check(key)
            return "ok"

        tool = PolicyGuardedTool(body)
        toolkit = Toolkit(tools=[tool])

        async def dispatch(session, key):
            agent = SimpleNamespace(
                toolkit=toolkit, state=AgentState(session_id=session)
            )
            agent.state.tool_context.activated_groups.append("basic")
            native, attributed = replies(None, None), tools(None, None)
            call = ToolCallBlock(
                id=uuid4().hex, name=tool.name, input=json.dumps({"label": session})
            )

            async def execute(tool_call):
                async for chunk in toolkit.call_tool(tool_call, agent.state):
                    self.check()
                    yield chunk

            async def reply():
                async for chunk in attributed.on_acting(
                    agent,
                    {"tool_call": call},
                    lambda **kwargs: native.on_acting(agent, kwargs, execute),
                ):
                    yield chunk

            with self.carrier.request(session, key):
                chunks = [v async for v in native.on_reply(agent, {}, reply)]
                if session == "stream":
                    self.assertEqual(chunks[0].content[0].text, "first")
                expected = "ok"
                if session == scenario:
                    prefix = "first" if session == "stream" else ""
                    expected = prefix + "tid_carrier_session_unacknowledged"
                self.assertEqual(chunks[-1].content[0].text, expected)
                self.check()

        await asyncio.wait_for(
            asyncio.gather(dispatch("one", "a"), dispatch("two", "a ")), 8
        )
        events = (root / "provider-events.jsonl").read_text().splitlines()
        self.assertEqual(len(events), 2)
        self.assertTrue(
            all(json.loads(row)["name"] == "session.start" for row in events)
        )

        await asyncio.wait_for(dispatch(scenario, "a"), 8)
        self.assertEqual(cleanup, [scenario])
        self.check()
