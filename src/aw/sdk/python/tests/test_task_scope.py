"""The shared resident Scope carrier against the actual Service."""

import asyncio
import os
import unittest
from unittest.mock import AsyncMock

import test_client
from aw_sdk import AwError
from aw_sdk.task_scope import TaskScope
from aw_sdk.transport import rpc


class TaskScopeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.fixture = test_client.Lifecycle()
        await self.fixture.asyncSetUp()
        self.endpoint = self.fixture.endpoint

    async def asyncTearDown(self) -> None:
        await self.fixture.asyncTearDown()

    async def start(self) -> None:
        await self.fixture.start()

    def instance(self, **options: object):
        return self.fixture.instance(**options)

    async def test_concurrent_submissions_enable_once(self) -> None:
        await self.start()
        client = self.instance(availability="required")
        await client.connect()
        scope = TaskScope(client, 2000, lambda _: True)
        await scope.open(os.getcwd(), {})
        scope.call = AsyncMock(wraps=scope.call)
        turns = await asyncio.gather(scope.next_submission(), scope.next_submission())
        self.assertEqual(turns, ["1", "2"])
        scope.call.assert_awaited_once_with("enable_submissions")
        await scope.close()

    async def test_submission_retries_only_confirmed_failures(self) -> None:
        scope = TaskScope(self.instance(), 1000, lambda _: True)
        scope.handle = {}
        scope.call = AsyncMock(side_effect=[AwError("busy"), {}])
        with self.assertRaisesRegex(AwError, "busy"):
            await scope.next_submission()
        self.assertEqual(await scope.next_submission(), "1")

        uncertain = TaskScope(self.instance(), 1000, lambda _: True)
        uncertain.handle = {}
        uncertain.call = AsyncMock(side_effect=AwError("ETIMEDOUT", request_sent=True))
        with self.assertRaisesRegex(AwError, "ETIMEDOUT"):
            await uncertain.next_submission()
        with self.assertRaisesRegex(RuntimeError, "validity failed"):
            await uncertain.next_submission()
        uncertain.call.assert_awaited_once()

    async def test_cancelled_waiter_does_not_replay_enable(self) -> None:
        scope = TaskScope(self.instance(), 1000, lambda _: True)
        scope.handle = {}
        started, resume = asyncio.Event(), asyncio.Event()

        async def enable(method: str) -> dict:
            started.set()
            await resume.wait()
            return {}

        scope.call = AsyncMock(side_effect=enable)
        async with asyncio.timeout(2):
            first = asyncio.create_task(scope.next_submission())
            await started.wait()
            first.cancel()
            resume.set()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertEqual(await scope.next_submission(), "1")
        scope.call.assert_awaited_once()

    async def test_close_allows_registered_calls_to_finish_before_release(self) -> None:
        await self.start()
        client = self.instance(availability="required")
        await client.connect()
        scope = TaskScope(client, 2000, lambda _: True)
        await scope.open(os.getcwd(), {})
        await scope.register(1, "first", "Read", {})
        closing = asyncio.create_task(scope.close())
        await asyncio.sleep(0)
        with self.assertRaisesRegex(RuntimeError, "closing"):
            await scope.register(2, "late", "Read", {})
        await asyncio.sleep(0)
        self.assertFalse(scope.admission.cancelled)
        await scope.finish(1, "first")
        await closing
        with self.assertRaisesRegex(RuntimeError, "closed"):
            await scope.finish(1, "first")
        self.assertFalse(client.tasks)

    async def test_cancel_after_finish_reply_drains_once_before_close(self) -> None:
        await self.check_cancelled_finish(confirmed=True)

    async def test_drain_timeout_preserves_only_the_cancelled_waiter(self) -> None:
        with self.assertLogs("aw_sdk._cleanup", level="WARNING") as logs:
            await self.check_cancelled_finish(confirmed=False)
        self.assertIn("cause=TimeoutError", "\n".join(logs.output))

    async def check_cancelled_finish(self, *, confirmed: bool) -> None:
        await self.start()
        client = self.instance(availability="required")
        await client.connect()
        scope = TaskScope(client, 2000, lambda _: True)
        await scope.open(os.getcwd(), {})
        await scope.register(1, "first", "Read", {})
        scope.timeout_ms = 100
        closing = asyncio.Event()
        call = scope.call

        async def cancel_on_reply(method: str, **fields: object) -> dict:
            result = await call(method, **fields)
            self.assertIs(result["retired"], True)
            caller.cancel("shutdown")
            await asyncio.sleep(0)
            return result if confirmed else {"retired": False}

        async def consume() -> None:
            try:
                await scope.finish(1, "first")
            finally:
                closing.set()
                await scope.close()

        scope.call = AsyncMock(side_effect=cancel_on_reply)
        caller = asyncio.create_task(consume())
        await asyncio.wait_for(closing.wait(), 2)
        if not confirmed:
            # Another caller waits on the same cleanup without a pending cancellation.
            with self.assertRaises(TimeoutError):
                await scope.close()
        with self.assertRaisesRegex(asyncio.CancelledError, "shutdown"):
            await caller
        self.assertTrue(caller.cancelled())
        scope.call.assert_awaited_once_with(
            "finish_invocation", sequence=1, call_id="first"
        )
        self.assertEqual(scope._invocations, set() if confirmed else {(1, "first")})
        self.assertTrue(scope.closed)
        self.assertFalse(client.tasks)

    async def test_unconfirmed_finish_keeps_the_invocation(self) -> None:
        scope = TaskScope(self.instance(), 1000, lambda _: True)
        scope.handle = {}
        scope._invocations.add((1, "first"))
        scope.call = AsyncMock(
            side_effect=[AwError("invocation_close_timeout"), {"retired": False}]
        )
        with self.assertRaisesRegex(AwError, "invocation_close_timeout"):
            await scope.finish(1, "first")
        self.assertEqual(scope._invocations, {(1, "first")})
        with self.assertRaisesRegex(AwError, "invalid_response"):
            await scope.finish(1, "first")
        self.assertEqual(scope._invocations, {(1, "first")})

    async def test_drain_timeout_still_releases_the_task(self) -> None:
        await self.start()
        client = self.instance(availability="required")
        await client.connect()
        scope = TaskScope(client, 2000, lambda _: True)
        await scope.open(os.getcwd(), {})
        await scope.register(1, "abandoned", "Read", {})
        scope.timeout_ms = 100
        with self.assertRaises(TimeoutError):
            await scope.close()
        self.assertTrue(scope.closed)
        self.assertFalse(client.tasks)

    async def test_task_carries_the_producer_contract_through_native_drain(self) -> None:
        await self.start()
        installed = []
        client = self.instance(availability="required")
        await client.connect()
        scope = TaskScope(client, 2000, lambda routes: installed.append(routes) or True)
        await scope.open(os.getcwd(), {}, acknowledge=False)
        self.assertEqual(len(installed), 1)
        hook = next(route for route in installed[0]["hooks"] if route["event"] == "tool.before")
        native = {**test_client.FIXTURE["native_before"], "cwd": os.getcwd()}
        # Routes install before the Task acknowledges; invocation admission waits for the bridge.
        self.assertEqual(scope.invocation_limit, 0)
        self.assertIsNone(scope.watch)
        await scope.acknowledge()
        self.assertGreater(scope.invocation_limit, 0)
        await scope.register(1, native["tool_use_id"], native["tool_name"], native["tool_input"])
        code, _, _ = await scope.invoke_native(hook, native)
        self.assertEqual(code, 0)
        await scope.finish(1, native["tool_use_id"])

        await scope.register(2, "mismatch", native["tool_name"], {})
        with self.assertRaisesRegex(AwError, "^invocation_input_mismatch$"):
            await scope.invoke_native(hook, {**native, "tool_use_id": "mismatch"})
        await scope.finish(2, "mismatch")
        await scope.register(3, "next", native["tool_name"], native["tool_input"])
        code, _, _ = await scope.invoke_native(hook, {**native, "tool_use_id": "next"})
        self.assertEqual(code, 0)
        await scope.finish(3, "next")

        await scope.close()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            scope.check()
        status = await rpc(self.endpoint, None, {"method": "status"}, 500)
        self.assertEqual(status["result"]["bindings"], 1)
        await client.close()
        status = await rpc(self.endpoint, None, {"method": "status"}, 500)
        self.assertEqual(status["result"]["bindings"], 0)

    async def test_failed_route_install_releases_the_unacknowledged_scope(self) -> None:
        await self.start()
        client = self.instance(availability="required")
        await client.connect()
        scope = TaskScope(client, 2000, lambda _: False)
        with self.assertRaisesRegex(AwError, "ready_not_confirmed"):
            await scope.open(os.getcwd(), {})
        self.assertFalse(client.tasks)

    async def test_invalidated_scope_fences_execution_and_allows_drain(self) -> None:
        await self.start()
        client = self.instance(availability="required")
        await client.connect()
        scope = TaskScope(client, 2000, lambda _: True)
        await scope.open(os.getcwd(), {})
        native = test_client.FIXTURE["native_before"]
        await scope.register(1, native["tool_use_id"], native["tool_name"], native["tool_input"])
        scope.invalidate(RuntimeError("bridge lease expired"))
        with self.assertRaisesRegex(RuntimeError, "AW scope bridge validity failed"):
            await scope.register(2, "second-call", native["tool_name"], native["tool_input"])
        # Cleanup bypasses the execution validity fence so active calls can drain.
        await scope.finish(1, native["tool_use_id"])
        await scope.close()
        await client.close()
        status = await rpc(self.endpoint, None, {"method": "status"}, 500)
        self.assertEqual(status["result"]["bindings"], 0)


if __name__ == "__main__":
    unittest.main()
