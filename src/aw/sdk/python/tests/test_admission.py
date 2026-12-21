"""Shared admission against the actual Service, independent of native frameworks."""

import asyncio
import json
import unittest
from types import SimpleNamespace

from aw_sdk import Admission, AwError
import test_client


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.fixture = test_client.Lifecycle()
        await self.fixture.asyncSetUp()
        config = json.loads(self.fixture.config.read_text())
        config["spec"]["agents"]["app"]["adapter"] = "sdk"
        config["spec"]["events"]["input.submit"] = {
            "enabled": True,
            "required": False,
            "steps": [],
        }
        self.fixture.config.write_text(json.dumps(config))
        self.client = self.fixture.instance(
            capabilities={
                "adapter": "sdk",
                "version": "aw-hook-source/v1",
                "entrypoint": "application",
                "events": {
                    event: ["observe"] for event in ["input.submit", "tool.before", "tool.after"]
                },
            }
        )
        self.gates = []

    async def asyncTearDown(self) -> None:
        try:
            for gate in self.gates:
                await gate.close()
        finally:
            await self.fixture.asyncTearDown()

    def gate(self, events: list[str], **options: object) -> Admission:
        gate = Admission(self.client, events=events, **options)
        self.gates.append(gate)
        return gate

    async def test_attachment_waits_once_and_recovers_on_a_new_task(self) -> None:
        self.client = self.fixture.instance(availability="required", capabilities=self.client.capabilities)
        with self.assertRaises(TimeoutError):
            await self.gate(["input.submit"], timeout_ms=100).prepare_attached()
        offline = self.gate(["input.submit"])
        with self.assertRaisesRegex(AwError, "attachment_pending"):
            await asyncio.wait_for(offline.prepare_attached(), 1)
        self.assertIsNone(offline.task)
        await self.fixture.start()
        await self.client.connect()
        with self.assertRaisesRegex(AwError, "admission_closed"):
            await offline.prepare_attached()
        fresh = self.gate(["input.submit"])
        await fresh.prepare_attached()
        self.assertFalse(fresh.fallback)

    async def test_input_waits_for_ready_and_freezes_one_shared_task(self) -> None:
        gate = self.gate(["input.submit", "tool.before", "tool.after"])
        first, second = asyncio.create_task(gate.prepare()), asyncio.create_task(gate.prepare())
        try:
            await asyncio.sleep(0.03)
            self.assertFalse(first.done())
            self.assertFalse(second.done())
            self.assertFalse(self.client.tasks)
            await self.fixture.start()
            await self.client.connect()
            await asyncio.gather(first, second)
            self.assertEqual(len(self.client.tasks), 1)
            self.assertFalse(gate.fallback)
            self.assertEqual(
                await gate.emit(
                    "input.submit",
                    {
                        "session_id": "session",
                        "turn_id": "turn",
                        "text": "hello",
                    },
                ),
                {"decision": "continue", "coverage": "not_configured"},
            )
        finally:
            await gate.close()
            await asyncio.gather(first, second, return_exceptions=True)

    async def test_optional_tool_fallback_and_input_deadline_remain_distinct(self) -> None:
        tool = self.gate(["tool.before", "tool.after"])
        await tool.prepare()
        self.assertTrue(tool.fallback)
        input_gate = self.gate(["input.submit"], timeout_ms=100)
        started = asyncio.get_running_loop().time()
        await input_gate.prepare()
        self.assertGreaterEqual(asyncio.get_running_loop().time() - started, 0.08)
        self.assertTrue(input_gate.fallback)

    async def test_required_timeout_and_explicit_errors_never_fall_back(self) -> None:
        self.client = self.fixture.instance(
            availability="required", capabilities=self.client.capabilities
        )
        gate = self.gate(["tool.after"], timeout_ms=100)
        with self.assertRaises(TimeoutError):
            await gate.prepare()
        self.assertIsNone(gate.task)
        self.client.last_error = AwError("policy_invalid")
        rejected = self.gate(["input.submit"])
        with self.assertRaisesRegex(AwError, "policy_invalid"):
            await rejected.prepare()
        self.assertIsNone(rejected.task)

    async def test_close_cancels_pending_admission_without_a_task(self) -> None:
        gate = self.gate(["input.submit"])
        waiting = asyncio.create_task(gate.prepare())
        await asyncio.sleep(0.02)
        await asyncio.gather(gate.close(), gate.close())
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assertIsNone(gate.task)
        self.assertFalse(self.client.tasks)
        with self.assertRaisesRegex(AwError, "admission_closed"):
            await gate.prepare()

    async def test_task_install_precedes_scope_acknowledgement(self) -> None:
        installing = asyncio.Event()
        installed = asyncio.Event()

        async def install(routes: dict) -> bool:
            self.assertIn("policy_revision", routes)
            installing.set()
            await installed.wait()
            return True

        await self.fixture.start()
        await self.client.connect()
        gate = self.gate(["tool.before"], install=install)
        preparing = asyncio.create_task(gate.prepare())
        try:
            await asyncio.wait_for(installing.wait(), 2)
            (child,) = self.client.tasks
            hook = next(route for route in child.routes["hooks"] if route["event"] == "tool.before")
            operation = {
                "method": "sdk_callback",
                "instance_id": child.binding["instance_id"],
                "event": "tool.before",
                "step_id": hook["step"],
                "native_input": {
                    "api_version": "aw-hook-source/v1",
                    "event": "tool.before",
                    "session_id": "session",
                    "call_id": "before-ack",
                    "name": "tool",
                    "input": {},
                },
                "close": False,
            }
            with self.assertRaisesRegex(AwError, "scope_unacknowledged"):
                await child.call(operation)
            installed.set()
            await preparing
            self.assertEqual((await child.call(operation))["code"], 0)
        finally:
            installed.set()
            await asyncio.gather(preparing, return_exceptions=True)
        await gate.close()
        self.assertFalse(self.client.tasks)

    async def test_task_install_failure_releases_the_unacknowledged_scope(self) -> None:
        await self.fixture.start()
        await self.client.connect()
        gate = self.gate(["tool.before"], install=lambda _: False)
        with self.assertRaisesRegex(AwError, "ready_not_confirmed"):
            await gate.prepare()
        self.assertFalse(self.client.tasks)


class AdmissionUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_permanent_error_precedes_pending_attachment(self) -> None:
        error = AwError("sdk_protocol_version")
        instance = SimpleNamespace(
            capabilities={"events": {"tool.before": []}},
            wait_for_attach=False,
            state="unavailable",
            closed=False,
            last_error=error,
        )
        gate = Admission(instance, events=["tool.before"])
        # Callers refuse the unchecked operation; the cause is diagnosed once by code.
        with self.assertLogs("aw_sdk.admission", level="WARNING") as logs:
            for _ in range(2):
                with self.assertRaises(AwError) as raised:
                    await gate.prepare_attached()
                self.assertEqual(raised.exception.code, "sdk_protocol_version")
                self.assertIsNot(raised.exception, error)
        self.assertIsNone(error.__traceback__)
        self.assertEqual(instance._reported_fault, "sdk_protocol_version")
        self.assertEqual(logs.output, ["WARNING:aw_sdk.admission:AW attachment degraded cause=sdk_protocol_version"])
        self.assertTrue(gate.cancelled)

    async def test_repeated_admission_failures_release_admissions_and_keep_traceback_empty(self) -> None:
        import gc
        import weakref
        from aw_sdk import Instance

        instance = Instance(
            endpoint="/tmp/aw-unused.sock",
            target="app",
            capabilities={"events": {"tool.before": ["observe"]}},
            availability="native_fallback",
            install=lambda _: True,
        )
        try:
            raise AwError("sdk_protocol_version")
        except AwError as caught:
            instance.last_error = caught
        instance.wait_for_attach = False
        instance.state = "unavailable"
        self.assertIsNone(instance.last_error.__traceback__)

        refs = []
        with self.assertLogs("aw_sdk.admission", level="WARNING") as logs:
            for index in range(100):
                gate = Admission(
                    instance,
                    events=["tool.before"],
                    environment={"REQUEST_TOKEN": f"secret-{index}"},
                )
                refs.append(weakref.ref(gate))
                with self.assertRaisesRegex(AwError, "^sdk_protocol_version$"):
                    await gate.prepare_attached()
                await gate.close()
                del gate
        gc.collect()
        self.assertEqual([ref() for ref in refs if ref() is not None], [])
        self.assertIsNone(instance.last_error.__traceback__)
        self.assertEqual(instance._reported_fault, "sdk_protocol_version")
        self.assertEqual(
            logs.output,
            ["WARNING:aw_sdk.admission:AW attachment degraded cause=sdk_protocol_version"],
        )
