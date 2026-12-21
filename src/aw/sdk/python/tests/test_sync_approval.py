"""Synchronous presenters must not hold the application's event loop open."""

import asyncio
import subprocess
import sys
import unittest
from contextvars import ContextVar
from threading import Event, Thread, current_thread
from unittest.mock import patch

from aw_sdk import AwError, Instance
from aw_sdk.approval import _present_sync, present_approvals
from aw_sdk.transport import SDK


async def blocked_presenter() -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    replies = []

    async def rpc(endpoint: str, identity: dict, operation: dict, timeout: int) -> dict:
        if operation["method"] == "approval_reply":
            replies.append(operation["response"]["decision"])
            return {"result": {}}
        return {"result": {"request": {"requestId": "one"}, "cancelled": []}}

    def present(request: dict, cancel: Event) -> None:
        loop.call_soon_threadsafe(started.set)
        Event().wait()

    instance = Instance(
        endpoint="/unused",
        target="app",
        capabilities={"adapter": "sdk", "events": {}},
        availability="required",
        install=lambda _: True,
        on_approval_requested=present,
    )
    instance.connection = {
        "identity": {},
        "handle": {"binding": {"instance_id": "app"}},
    }
    with patch("aw_sdk.approval.rpc", rpc):
        instance._start_presenter()
        await asyncio.wait_for(started.wait(), 2)
        await instance.stop()
    if replies != ["cancelled"]:
        raise AssertionError(replies)


class SyncApprovalTests(unittest.IsolatedAsyncioTestCase):
    def test_process_exits_with_a_blocked_presenter(self) -> None:
        subprocess.run([sys.executable, __file__], check=True, timeout=5)

    async def test_cancelled_prompts_hold_slots_until_their_threads_return(
        self,
    ) -> None:
        loop = asyncio.get_running_loop()
        prompts, polls, replies = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        started = asyncio.Queue()
        gates = [Event() for _ in range(9)]
        workers = []

        async def rpc(endpoint: str, identity: dict, op: dict, timeout: int) -> dict:
            if op["method"] == "approval_reply":
                replies.put_nowait(op["response"])
                return {"result": {}}
            polls.put_nowait(op["active"])
            return {"result": await prompts.get()}

        def present(request: dict, cancel: Event) -> str:
            key = request["requestId"]
            workers.append(current_thread())
            loop.call_soon_threadsafe(started.put_nowait, key)
            gates[int(key)].wait(5)
            return "allow_once"

        with patch("aw_sdk.approval.rpc", rpc):
            session = asyncio.create_task(
                present_approvals("/unused", {}, "app", present)
            )
            try:
                async with asyncio.timeout(4):
                    self.assertEqual(await polls.get(), [])
                    for index in range(9):
                        key = str(index)
                        prompts.put_nowait(
                            {
                                "request": {"requestId": key},
                                "cancelled": [str(index - 1)] if index else [],
                            }
                        )
                        self.assertEqual(await polls.get(), [key])
                        if index < 4:
                            self.assertEqual(await started.get(), key)
                    self.assertEqual(len(workers), 4)
                    self.assertTrue(all(t.daemon and t.is_alive() for t in workers))
                    gates[0].set()
                    self.assertEqual(await started.get(), "8")
                    gates[8].set()
                    reply = await replies.get()
                    self.assertEqual(reply["requestId"], "8")
                    self.assertEqual(reply["decision"], "allow_once")
            finally:
                session.cancel()
                for gate in gates:
                    gate.set()
                await asyncio.gather(session, return_exceptions=True)
                for worker in workers:
                    worker.join(timeout=1)
                    self.assertFalse(worker.is_alive())

    async def test_stop_start_keeps_occupied_slots(self) -> None:
        await self.check_occupied_slots(reconnect=False)

    async def test_reconnect_keeps_occupied_slots(self) -> None:
        await self.check_occupied_slots(reconnect=True)

    async def check_occupied_slots(self, *, reconnect: bool) -> None:
        loop = asyncio.get_running_loop()
        prompts, polls, started = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        gates = [Event() for _ in range(6)]
        generation = 0

        async def rpc(
            endpoint: str, identity: dict | None, op: dict, timeout: int
        ) -> dict:
            nonlocal generation
            if op["method"] == "status":
                generation += 1
                return {
                    "identity": {"generation": generation},
                    "result": {"sdk_protocol": SDK},
                }
            if op["method"] == "registration":
                return {
                    "result": {
                        "state": "ready",
                        "routes": {},
                        "policy_revision": "rev",
                        "handle": {"binding": {"instance_id": str(generation)}},
                    }
                }
            if op["method"] == "approval_reply":
                return {"result": {}}
            polls.put_nowait(op["active"])
            key = await prompts.get()
            if key is None:
                raise AwError("stale_service")
            return {"result": {"request": {"requestId": key}, "cancelled": []}}

        def present(request: dict, cancel: Event) -> str:
            key = request["requestId"]
            loop.call_soon_threadsafe(started.put_nowait, key)
            gates[int(key)].wait(5)
            return "allow_once"

        instance = Instance(
            endpoint="/unused",
            target="app",
            capabilities={"adapter": "sdk", "events": {}},
            availability="required",
            install=lambda _: True,
            on_approval_requested=present,
            reconnect_ms=100,
        )
        workers = []

        def worker(**kwargs: object) -> Thread:
            workers.append(Thread(**kwargs))
            return workers[-1]

        with (
            patch("aw_sdk.client.rpc", rpc),
            patch("aw_sdk.approval.rpc", rpc),
            patch("aw_sdk.approval.Thread", worker),
        ):
            try:
                async with asyncio.timeout(4):
                    instance.start()
                    self.assertEqual(await polls.get(), [])
                    for key in "0123":
                        prompts.put_nowait(key)
                        self.assertEqual(await started.get(), key)
                        await polls.get()
                    if reconnect:
                        prompts.put_nowait(None)
                    else:
                        await instance.stop()
                        instance.start()
                    self.assertEqual(await polls.get(), [])
                    self.assertEqual(generation, 2 if reconnect else 1)
                    prompts.put_nowait("4")
                    prompts.put_nowait("5")
                    self.assertEqual(await polls.get(), ["4"])
                    self.assertEqual(await polls.get(), ["4", "5"])
                    self.assertEqual(len(workers), 4)
                    gates[0].set()
                    self.assertEqual(await started.get(), "4")
                    self.assertEqual(len(workers), 5)
            finally:
                await instance.stop()
                for gate in gates:
                    gate.set()
                for thread in workers:
                    thread.join(timeout=1)
                    self.assertFalse(thread.is_alive())

    async def test_presenter_preserves_context_result_and_exception(self) -> None:
        context = ContextVar("request")
        context.set("one")

        def present(request: dict, cancel: Event) -> str:
            self.assertTrue(current_thread().daemon)
            self.assertEqual(context.get(), "one")
            return request["decision"]

        slots = asyncio.BoundedSemaphore(1)
        decision = await _present_sync(
            present, {"decision": "allow_once"}, Event(), slots
        )
        self.assertEqual(decision, "allow_once")
        with self.assertRaises(KeyError):
            await _present_sync(present, {}, Event(), slots)

        def exhausted(request: dict, cancel: Event) -> None:
            raise StopIteration

        with self.assertRaisesRegex(RuntimeError, "StopIteration"):
            await _present_sync(exhausted, {}, Event(), slots)


if __name__ == "__main__":
    asyncio.run(blocked_presenter())
