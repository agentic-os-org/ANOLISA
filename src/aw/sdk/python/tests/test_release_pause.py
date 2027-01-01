"""A stopped instance can retry releases without restarting its background loop."""

import asyncio
import unittest
from unittest.mock import patch

from aw_sdk import AwError, Instance, Task
from aw_sdk._cleanup import schedule_release_retry


class ReleasePauseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.instance = Instance(
            endpoint="/unused",
            target="app",
            capabilities={"adapter": "sdk", "events": {}},
            availability="required",
            install=lambda _: True,
        )
        self.instance.connection = {"identity": {"generation": "one"}}
        self.addAsyncCleanup(self.instance.stop)

    def task(self, name: str) -> Task:
        task = Task(self.instance, self.instance.connection)
        task.binding = {"instance_id": name}
        self.instance.tasks.add(task)
        return task

    def assert_paused(self) -> None:
        self.assertTrue(self.instance._release_paused)
        self.assertIsNone(self.instance._release_loop)

    async def test_stop_finishes_only_the_current_background_release(self) -> None:
        first, second = self.task("first"), self.task("second")
        self.instance._releases = {first: None, second: None}
        entered, resume = asyncio.Event(), asyncio.Event()
        attempts = []

        async def rpc(endpoint: str, identity: dict, op: dict, timeout: int) -> dict:
            if op["method"] == "release_instance":
                attempts.append(op["instance_id"])
                entered.set()
                await resume.wait()
            return self.instance.connection

        with patch("aw_sdk.client.rpc", rpc):
            async with asyncio.timeout(3):
                schedule_release_retry(self.instance, immediate=True)
                await entered.wait()
                loop = self.instance._release_loop
                stopping = asyncio.create_task(self.instance.stop())
                try:
                    await asyncio.gather(loop, return_exceptions=True)
                    await asyncio.sleep(0)
                    self.assertFalse(stopping.done())
                finally:
                    resume.set()
                    await stopping
        self.assertEqual(attempts, ["first"])
        self.assertTrue(first.closed)
        self.assertEqual(list(self.instance._releases), [second])
        self.assertIsNone(self.instance._reconciling)
        self.assert_paused()

    async def test_first_failure_after_stop_stays_queued(self) -> None:
        await self.instance.stop()
        task = self.task("late")
        with (
            patch("aw_sdk.client.rpc", side_effect=AwError("instance_release_timeout")),
            self.assertLogs("aw_sdk.client", level="WARNING"),
        ):
            await task.close_attachment()
        self.assertIn(task, self.instance._releases)
        self.assert_paused()

    async def test_manual_retry_after_stop_keeps_the_loop_paused(self) -> None:
        task = self.task("pending")
        attempts = []

        async def rpc(endpoint: str, identity: dict, op: dict, timeout: int) -> dict:
            if op["method"] == "release_instance":
                attempts.append(op["instance_id"])
                if len(attempts) < 3:
                    raise AwError("instance_release_timeout")
            return self.instance.connection

        with patch("aw_sdk.client.rpc", rpc):
            with self.assertLogs("aw_sdk.client", level="WARNING"):
                await task.close_attachment()
            await self.instance.stop()
            await self.instance.retry_release()
            self.assertEqual(attempts, ["pending"] * 2)
            self.assertIn(task, self.instance._releases)
            self.assert_paused()
            await self.instance.retry_release()
        self.assertEqual(attempts, ["pending"] * 3)
        self.assertTrue(task.closed)
        self.assertFalse(self.instance._releases)
        self.assert_paused()

    async def test_reconciliation_can_stop_its_own_instance(self) -> None:
        task = self.task("pending")
        self.instance._releases[task] = None

        async def rpc(endpoint: str, identity: dict, op: dict, timeout: int) -> dict:
            # Discovery runs in the sweep. The release runs in a shielded child.
            await self.instance.stop()
            return self.instance.connection

        with patch("aw_sdk.client.rpc", rpc):
            await asyncio.wait_for(self.instance.retry_release(), 2)
        self.assertTrue(task.closed)
        self.assert_paused()
