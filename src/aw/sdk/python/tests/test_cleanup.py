"""Exercise uncertain event and registration cleanup against the Service."""

import asyncio
import unittest
from unittest.mock import patch

import test_client
from aw_sdk import AwError
from aw_sdk.transport import rpc


class CleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.fixture = test_client.Lifecycle()
        await self.fixture.asyncSetUp()
        self.addAsyncCleanup(self.fixture.asyncTearDown)
        await self.fixture.start()
        self.instance = self.fixture.instance(availability="required")
        await self.instance.connect()
        self.task = await self.instance.task()

    async def test_failed_event_drain_fences_only_its_task(self) -> None:
        sibling = await self.instance.task()
        original = ValueError("native failure")
        with (
            patch.object(self.task, "_invoke_step", side_effect=original),
            patch.object(self.task, "close_event", side_effect=AwError("event_reply_unavailable")),
            self.assertRaises(ValueError) as raised,
        ):
            await self.task.invoke_native({}, {})
        self.assertIs(raised.exception, original)
        self.assertFalse(self.task._active_scope())
        with self.assertRaises(AwError):
            await self.task.call({"method": "status"})
        self.assertTrue(sibling._active_scope())
        await sibling.call({"method": "status"})

    async def test_rejected_input_never_opened_an_event(self) -> None:
        with patch.object(self.task, "close_event", side_effect=AwError("sdk_input_invalid")):
            await self.task.abort_event({}, {})
        self.assertTrue(self.task._active_scope())

    async def test_root_drains_children_after_repeated_release_failure(self) -> None:
        sibling = await self.instance.task()
        failed = self.task.binding["instance_id"]
        attempts = []

        async def unavailable(endpoint, identity, operation, timeout_ms):
            if operation["method"] == "release_instance":
                attempts.append(operation["instance_id"])
                if attempts[-1] == failed:
                    raise AwError("event_reply_unavailable")
            return await rpc(endpoint, identity, operation, timeout_ms)

        with patch("aw_sdk.client.rpc", unavailable):
            await self.task.close_attachment()
            await self.instance.close()
        self.assertCountEqual(attempts, [failed, failed, sibling.binding["instance_id"]])
        self.assertTrue(self.task.closed and sibling.closed)
        self.assertFalse(self.instance.tasks)
        self.assertFalse(self.instance._releases)
        self.assertEqual(self.instance.state, "closed")
        status = await rpc(self.fixture.endpoint, None, {"method": "status"}, 500)
        self.assertEqual(status["result"]["bindings"], 0)

    async def test_unconfirmed_root_keeps_its_handle_and_pending_child_for_retry(self) -> None:
        connection = self.instance.connection
        with patch("aw_sdk.client.rpc", side_effect=AwError("event_reply_unavailable")):
            await self.task.close_attachment()
            for reply in (
                {"state": "closing", "handle": connection["handle"]},
                {"state": "released", "handle": {"wrong": "registration"}},
            ):
                with patch.object(self.instance, "_registration", return_value=reply):
                    with self.assertRaisesRegex(AwError, "release_not_confirmed"):
                        await self.instance.close()
        self.assertFalse(connection.get("released"))
        self.assertIn(self.task, self.instance.tasks)
        self.assertIn(self.task, self.instance._releases)
        await self.instance.close()
        self.assertTrue(connection["released"])
        self.assertTrue(self.task.closed)

    async def test_lost_root_acknowledgement_is_retried_with_original_handle(self) -> None:
        release = self.instance._registration
        connection = self.instance.connection

        async def lost(identity, command):
            await release(identity, command)
            raise AwError("ETIMEDOUT", unavailable=True, request_sent=True)

        with (
            patch.object(self.instance, "_registration", lost),
            self.assertLogs(level="WARNING"),
        ):
            await self.instance.close()
        self.assertFalse(connection.get("released"))
        await self.instance.close()
        self.assertTrue(connection["released"])

    async def test_shutdown_cancellation_survives_child_failure_and_root_drain(self) -> None:
        entered, resume = asyncio.Event(), asyncio.Event()

        async def delayed(endpoint, identity, operation, timeout_ms):
            if operation["method"] == "release_instance":
                entered.set()
                await resume.wait()
                raise AwError("event_reply_unavailable")
            return await rpc(endpoint, identity, operation, timeout_ms)

        with patch("aw_sdk.client.rpc", delayed):
            closing = asyncio.create_task(self.instance.close())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                closing.cancel("native cancellation")
            finally:
                resume.set()
            with self.assertRaisesRegex(asyncio.CancelledError, "native cancellation"):
                await closing
        self.assertTrue(self.task.closed)
        self.assertFalse(self.instance.tasks)

    async def test_failed_event_drain_does_not_confirm_a_lost_child_release(self) -> None:
        with patch.object(self.task, "close_event", side_effect=AwError("event_reply_unavailable")):
            await self.task.abort_event({}, {})
        with patch("aw_sdk.client.rpc", side_effect=AwError("ETIMEDOUT", unavailable=True)):
            await self.task.close_attachment()
        self.assertFalse(self.task.closed)
        self.assertIn(self.task, self.instance._releases)
        await self.instance.retry_release()
        self.assertTrue(self.task.closed)
