"""Native Toolkit stream ownership across reply and plugin shutdown."""

import asyncio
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

from aw_sdk import AwError
from aw_sdk.tid_carrier import TidCarrier, SLOTS, STRIDE


class StreamAttribution(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(os.environ.get("AW_TID_NATIVE_TEST"), "requires AgentScope")
    async def test_public_stream_close_and_reply_drain(self):
        from agentscope.message import ToolCallBlock
        from agentscope.state import AgentState
        from agentscope.tool import FunctionTool, Toolkit
        from aw_sdk_qwenpaw._carrier_middleware import Attribution, ToolBindings

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        table = root / "threads"
        table.write_bytes(bytes(SLOTS * STRIDE))
        table.chmod(0o600)
        resolver = SimpleNamespace(resolve=lambda *args, **kwargs: 7)
        carrier = TidCarrier.from_mmap_file(table, resolver)
        bindings = ToolBindings(carrier)
        self.addAsyncCleanup(bindings.close)
        with table.open("rb") as source:
            view = self.enterContext(
                mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ)
            )

        def state():
            return struct.unpack_from(
                "=QQ", view, threading.get_native_id() % SLOTS * STRIDE
            )[1]

        expected = (7 << 32) | 1
        finalized = []
        waiting = asyncio.Event()
        finalizer_gate = asyncio.Event()
        finalizer_gate.set()
        closing = asyncio.Event()

        def sync_inner():
            try:
                yield str(state())
                yield str(state())
            finally:
                finalized.append(state())

        async def async_inner():
            try:
                yield str(state())
                waiting.set()
                await asyncio.Event().wait()
            finally:
                closing.set()
                await finalizer_gate.wait()
                finalized.append(state())

        async def deferred(asynchronous: bool = False) -> str:
            """Open the streaming tool after its asynchronous setup."""
            await asyncio.sleep(0)
            return async_inner() if asynchronous else sync_inner()

        stream_tool = FunctionTool(deferred)
        toolkit = Toolkit(tools=[stream_tool])
        bindings.bind(toolkit)
        agent = SimpleNamespace(state=AgentState(session_id="one"), toolkit=toolkit)
        agent.state.tool_context.activated_groups.append("basic")

        def public(asynchronous):
            call = ToolCallBlock(
                id=uuid4().hex,
                name="deferred",
                input=json.dumps({"asynchronous": asynchronous}),
            )
            return toolkit.call_tool(call, agent.state)

        with carrier.request("one"):
            for asynchronous in [False, True]:
                stream = public(asynchronous)
                self.assertEqual(int((await anext(stream)).content[0].text), expected)
                self.assertEqual(state(), 0)
                await stream.aclose()
                self.assertEqual(finalized.pop(), expected)
                self.assertEqual(state(), 0)

            # Simulate a native layer retaining a suspended public iterator and
            # dropping the close at reply exit. Keep a reference to rule out GC.
            stream = public(True)

            async def reply():
                yield await anext(stream)

            middleware = Attribution(bindings, "app", "/workspace", None)
            outer = middleware.on_reply(agent, {}, reply)
            await anext(outer)
            await outer.aclose()
            self.assertEqual(finalized.pop(), expected)
            await stream.aclose()
            self.assertEqual(state(), 0)

            # The reply owns this still-running child pull. Its drain waits for
            # the attributed finalizer even when Toolkit adopts cancellation.
            stream = public(True)
            outer = middleware.on_reply(agent, {}, reply)
            await anext(outer)
            pull = asyncio.create_task(anext(stream))
            await asyncio.wait_for(waiting.wait(), 2)
            await asyncio.wait_for(outer.aclose(), 2)
            self.assertEqual(finalized.pop(), expected)
            await pull
            await stream.aclose()
            self.assertEqual(state(), 0)

            waiting.clear()
            stream = public(True)
            await anext(stream)
            pull = asyncio.create_task(anext(stream))
            await asyncio.wait_for(waiting.wait(), 2)
            pull.cancel()
            interrupted = await pull
            self.assertIn("interrupt", interrupted.content[0].text.lower())
            await stream.aclose()
            self.assertEqual(finalized, [expected])
            self.assertEqual(state(), 0)

            finalizer_gate.clear()
            closing.clear()
            stream = public(True)
            await anext(stream)
            with patch("aw_sdk._tid_streams._CLEANUP_TIMEOUT", 0.05):
                cleanup = asyncio.create_task(stream.aclose())
                try:
                    await asyncio.wait_for(closing.wait(), 1)
                    cleanup.cancel()
                    with self.assertRaisesRegex(AwError, "cleanup_timeout"):
                        await asyncio.wait_for(cleanup, 1)
                    with self.assertRaisesRegex(AwError, "tid_carrier_busy"):
                        await bindings.close()
                    with self.assertRaisesRegex(AwError, "cleanup_fenced"):
                        await anext(public(False))
                    self.assertEqual(state(), 0)
                finally:
                    finalizer_gate.set()
            async with asyncio.timeout(1):
                while carrier._streams.jobs:
                    await asyncio.sleep(0)
            self.assertEqual(finalized, [expected, expected])
            self.assertEqual(state(), 0)

        # A replacement installed after the final lookup belongs to the app.
        installed = stream_tool._func

        @wraps(installed)
        async def latest(*args, **kwargs):
            return await installed(*args, **kwargs)

        stream_tool._func = latest
        await bindings.close()
        self.assertIs(stream_tool._func, latest)
        plain = await latest()
        self.assertEqual(next(plain), "0")
        plain.close()
        self.assertEqual(finalized[-1], 0)
