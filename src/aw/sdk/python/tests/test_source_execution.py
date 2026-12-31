"""Exercise execution identity through the public tool wrappers."""

import asyncio
import unittest
from collections.abc import AsyncIterator, Iterator
from dataclasses import FrozenInstanceError
from unittest.mock import AsyncMock

from aw_sdk import AwError
from aw_sdk.sources import ExecutionContext, SourceDenied, current_execution_context
from source_fixture import fake_source


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        async def decide(event: str, payload: dict) -> dict:
            await asyncio.sleep(0)
            current = current_execution_context()
            if current is not None:
                self.assertNotEqual(current.call_id, payload["call_id"])
            return {"decision": "block" if payload["name"] == "deny" else "continue"}

        self.source, _ = fake_source(decide)
        self.addAsyncCleanup(self.source.close)

    async def test_concurrent_calls_keep_the_admitted_identity(self) -> None:
        barrier = asyncio.Barrier(2)

        async def run(name: str) -> None:
            async with self.source.session(session_id=name) as session:

                async def read(args: dict) -> str:
                    await barrier.wait()
                    identity = await asyncio.to_thread(current_execution_context)
                    before = session.task.events[0][1]
                    self.assertEqual(
                        identity,
                        ExecutionContext(
                            session.task.binding["instance_id"],
                            name,
                            before["call_id"],
                            "read",
                        ),
                    )
                    with self.assertRaises(FrozenInstanceError):
                        identity.session_id = "changed"
                    return identity.call_id

                result = await session.wrap_tool(read)({})
                self.assertEqual(result, session.task.events[1][1]["call_id"])
                self.assertIsNone(current_execution_context())

        async with asyncio.timeout(3):
            await asyncio.gather(run("left"), run("right"))

    async def test_nested_exit_restores_caller_and_revokes_late_work(self) -> None:
        session = self.source.session(session_id="native")
        offline, _ = fake_source(
            AsyncMock(return_value={"decision": "continue"}),
            events=["tool.before"],
            availability="native_fallback",
            fallback=True,
        )
        self.addAsyncCleanup(offline.close)
        fallback = offline.session(session_id="offline")
        late = []
        release = asyncio.Event()

        async def delayed() -> ExecutionContext | None:
            await release.wait()
            return current_execution_context()

        def inner(args: dict) -> str:
            self.assertEqual(current_execution_context().call_id, args["id"])
            late.append(asyncio.create_task(delayed()))
            if args["id"] == "fail":
                raise ValueError("native error")
            if args["id"] == "cancel":
                raise asyncio.CancelledError
            return "ok"

        async def outer(args: dict) -> str:
            parent = current_execution_context()
            self.assertEqual(parent.tool_name, "outer")
            wrapped = session.wrap_tool(inner, extract_call_id=lambda arg: arg["id"])
            self.assertEqual(await wrapped({"id": "nested"}), "ok")
            self.assertIs(current_execution_context(), parent)
            for name, error in (
                ("fail", ValueError),
                ("cancel", asyncio.CancelledError),
            ):
                with self.assertRaises(error):
                    await wrapped({"id": name})
                self.assertIs(current_execution_context(), parent)
            with self.assertRaises(SourceDenied):
                await session.wrap_tool(inner, name="deny")({"id": "denied"})
            self.assertIs(current_execution_context(), parent)
            check = fallback.wrap_tool(
                lambda _: current_execution_context(), name="offline"
            )
            self.assertIsNone(await check({}))
            self.assertIs(current_execution_context(), parent)
            release.set()
            self.assertEqual(await asyncio.gather(*late), [None] * 3)
            return "complete"

        self.assertEqual(await session.wrap_tool(outer)({}), "complete")
        self.assertIsNone(current_execution_context())

    async def test_stream_steps_restore_the_consumer(self) -> None:
        session = self.source.session()
        closed = []

        async def stream(args: dict) -> AsyncIterator[str]:
            try:
                yield current_execution_context().call_id
            finally:
                closed.append(current_execution_context().call_id)

        def buffered(args: dict) -> Iterator[str]:
            yield current_execution_context().tool_name

        items = session.wrap_tool(stream)({})
        call_id = await anext(items)
        self.assertIsNone(current_execution_context())
        await items.aclose()
        self.assertEqual(closed, [call_id])
        replay = await session.wrap_tool(buffered, buffer_stream=True)({})
        self.assertEqual(list(replay), ["buffered"])
        self.assertIsNone(current_execution_context())

    async def test_rejected_lazy_results_close_in_the_child(self) -> None:
        self.source.instance.capabilities["failure_actions"] = {
            "tool.after": ["withhold_result"]
        }
        session = self.source.session()
        await session.prepare()
        session.task.routes["hooks"].append(
            {"event": "tool.after", "on_error": "withhold_result"}
        )
        closed = []

        def stream() -> Iterator[str]:
            try:
                yield "first"
            finally:
                closed.append(current_execution_context().tool_name)

        async def async_stream() -> AsyncIterator[str]:
            try:
                yield "first"
            finally:
                await asyncio.sleep(0)
                closed.append(current_execution_context().tool_name)

        async def child(args: dict) -> Iterator[str] | AsyncIterator[str]:
            if args["async"]:
                items = async_stream()
                await anext(items)
            else:
                items = stream()
                next(items)
            return items

        async def parent(args: dict) -> str:
            for asynchronous in (False, True):
                with self.assertRaisesRegex(
                    AwError, "source_stream_withhold_requires_buffering"
                ):
                    await session.wrap_tool(child)({"async": asynchronous})
                self.assertEqual(current_execution_context().tool_name, "parent")
            return "ok"

        await session.wrap_tool(parent)({})
        self.assertEqual(closed, ["child", "child"])
