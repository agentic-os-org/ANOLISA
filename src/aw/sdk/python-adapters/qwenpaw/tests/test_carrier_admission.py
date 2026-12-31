"""Lifecycle ownership across immutable reply scopes and SDK registrations."""

import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from aw_sdk import AwError, Task
from aw_sdk.tid_carrier import SessionSlotResolver
from aw_sdk_qwenpaw._carrier_admission import SessionAdmissions


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.instance = SimpleNamespace(
            connection={"handle": {"binding": {"instance_id": "root"}}},
            target="app", closed=False, _releases={},
        )
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "sessions"
        self.admissions = SessionAdmissions(
            self.instance, SimpleNamespace(resolver=SessionSlotResolver(self.path))
        )
        self.started = set()
        self.addAsyncCleanup(self.admissions.close)

    def publish(self, instance, epoch, cwd="/workspace"):
        snapshot = {
            "version": "aw-sec-session-registry/v1alpha2",
            "next_slot": 2,
            "sessions": {
                "one": {
                    "slot": 1,
                    "active": True,
                    "adapter": "qwenpaw",
                    "binding_id": "app",
                    "cwd": cwd,
                    "instance_id": instance,
                    "session_epoch": epoch,
                }
            },
        }
        tmp = self.path.with_suffix(".new")
        tmp.write_text(json.dumps(snapshot))
        tmp.chmod(0o600)
        tmp.replace(self.path)

    def scope(self, instance, invoke, steps=("bind",)):
        return SimpleNamespace(
            fallback=False,
            connection=self.instance.connection,
            cwd="/workspace",
            environment={},
            close=AsyncMock(),
            binding={"instance_id": instance},
            routes={
                "hooks": [{"event": "session.start", "step": step} for step in steps]
            },
            invoke_native=invoke,
        )

    async def test_concurrent_admission_and_registration_change(self):
        called, resume = asyncio.Event(), asyncio.Event()
        epochs = []

        async def bind(_hook, payload):
            epochs.append(payload["session_binding_epoch"])
            called.set()
            await resume.wait()
            self.publish("root", epochs[0])
            return 0, b"", b""

        async def unexpected(*args):
            self.fail("duplicate session.start")

        lifecycle = self.scope("first", bind)
        self.instance.task = AsyncMock(return_value=lifecycle)
        first = asyncio.create_task(
            self.admissions.observe(
                self.started, "one", self.scope("reply-1", unexpected)
            )
        )
        await asyncio.wait_for(called.wait(), 2)
        self.assertFalse(self.started)
        second = asyncio.create_task(
            self.admissions.observe(
                self.started, "one", self.scope("second", unexpected)
            )
        )
        tool = asyncio.create_task(self.admissions.owner("one"))
        await asyncio.sleep(0)
        self.assertFalse(second.done())
        self.assertFalse(tool.done())
        resume.set()
        await asyncio.wait_for(asyncio.gather(first, second), 2)
        self.assertEqual(
            await tool, {"instance_id": "root", "session_epoch": epochs[0]}
        )
        self.instance.task.assert_awaited_once()
        lifecycle.close.assert_awaited_once()
        self.assertEqual(len(epochs), 1)
        self.assertEqual(self.started, {"one"})
        self.instance.connection = {"handle": {"binding": {"instance_id": "root"}}}
        with self.assertRaisesRegex(AwError, "unacknowledged"):
            await self.admissions.owner("one")

    async def test_failed_start_cannot_adopt_active_row(self):
        async def neutral(_hook, _payload):
            return 0, b"", b""

        async def failed(_hook, _payload):
            raise TimeoutError()

        self.publish("prior", "old-epoch")
        # Even an instance ID matching a stale row requires this attempt's epoch.
        for instance, invoke in [("prior", neutral), ("new", neutral), ("new", failed)]:
            self.instance.connection = {"handle": {"binding": {"instance_id": "root"}}}
            lifecycle = self.scope(instance, invoke)
            self.instance.task = AsyncMock(return_value=lifecycle)
            with self.assertRaisesRegex(AwError, "tid_carrier_binding_mismatch"):
                await self.admissions.observe(
                    self.started, "one", self.scope(instance, invoke)
                )
            lifecycle.close.assert_awaited_once()
            with self.assertRaisesRegex(AwError, "unacknowledged"):
                await self.admissions.owner("one")
        self.assertFalse(self.started)

    async def test_changed_registration_releases_uncertain_scope(self):
        lifecycle = self.scope("pending", AsyncMock(side_effect=TimeoutError))
        self.instance.task = AsyncMock(return_value=lifecycle)
        with self.assertRaises(TimeoutError):
            await self.admissions.observe(
                self.started, "one", self.scope("first-reply", None)
            )
        lifecycle.close.assert_not_awaited()
        self.instance.connection = {"handle": {"binding": {"instance_id": "root"}}}
        with self.assertRaisesRegex(AwError, "unacknowledged"):
            await self.admissions.owner("one")
        lifecycle.close.assert_awaited_once()
        lifecycle.invoke_native.assert_awaited_once()

    async def test_cancelled_release_is_shared_by_later_reply(self):
        releasing, finish = asyncio.Event(), asyncio.Event()
        # Unblock teardown even if admission fails before the release starts.
        self.addCleanup(finish.set)

        async def callback(operation, _timeout):
            payload = operation["native_input"]
            self.publish("root", payload["session_binding_epoch"], lifecycle.cwd)
            return {"code": 0, "stdout": [], "stderr": []}

        async def release():
            releasing.set()
            await finish.wait()
            lifecycle.closed = True

        lifecycle = Task(
            self.instance,
            self.instance.connection,
            cwd=self.path.parent,
            environment={},
        )
        reply = self.scope("reply", None)
        reply.cwd = lifecycle.cwd
        lifecycle.routes = reply.routes
        lifecycle.binding = {"instance_id": "lifecycle"}
        self.instance.timeout_ms = 1000
        lifecycle._release = AsyncMock(side_effect=release)
        lifecycle.call = AsyncMock(side_effect=callback)
        self.instance.task = AsyncMock(return_value=lifecycle)

        def observe():
            return self.admissions.observe(self.started, "one", reply)

        first = asyncio.create_task(observe())
        await asyncio.wait_for(releasing.wait(), 1)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(observe())
        direct = asyncio.create_task(self.admissions.owner("one"))
        try:
            await asyncio.sleep(0)
            self.assertFalse(second.done())
            self.assertFalse(direct.done())
        finally:
            finish.set()
        await asyncio.wait_for(second, 1)
        self.assertEqual((await direct)["instance_id"], "root")
        self.assertEqual(self.started, {"one"})
        self.assertTrue(lifecycle.closed)
        lifecycle._release.assert_awaited_once()
        lifecycle.call.assert_awaited_once()

    async def test_uncertain_observer_is_never_replayed(self):
        # Exercise an observer on either side of the durable binding. An
        # existing matching row alone cannot identify a failed sibling.
        for steps in (("observed", "bind"), ("bind", "observed")):
            self.instance.connection = {"handle": {"binding": {"instance_id": "root"}}}
            calls = []

            async def invoke(hook, payload):
                calls.append(hook["step"])
                if hook["step"] == "observed":
                    raise TimeoutError()
                self.publish("root", payload["session_binding_epoch"])
                return 0, b"", b""

            lifecycle = self.scope("lifecycle", invoke, steps)
            self.instance.task = AsyncMock(return_value=lifecycle)
            reply = self.scope("reply", None, steps)
            with self.assertRaises(TimeoutError):
                await self.admissions.observe(self.started, "one", reply)
            with self.assertRaisesRegex(AwError, "step_uncertain"):
                await self.admissions.observe(self.started, "one", reply)
            self.assertEqual(calls, list(steps[: steps.index("observed") + 1]))
            self.assertFalse(self.started)
            with self.assertRaisesRegex(AwError, "unacknowledged"):
                await self.admissions.owner("one")
