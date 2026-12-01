"""Exercise stream lifetime and timeout semantics across task boundaries."""

import asyncio
from contextvars import ContextVar
from unittest.mock import patch

from aw_sdk import AwError
from tid_carrier_fixture import CarrierCase


class StreamTests(CarrierCase):
    async def test_asyncio_timeout_spans_generator_yields(self):
        for mode in ("native", "wrap", "manage"):
            with self.subTest(mode=mode):
                tasks = []
                slot = int(mode == "wrap")

                async def source():
                    try:
                        async with asyncio.timeout(0.03):
                            tasks.append(asyncio.current_task())
                            yield self.check(slot)
                            tasks.append(asyncio.current_task())
                            await asyncio.sleep(0.10)
                            yield "late"
                    finally:
                        tasks.append(asyncio.current_task())
                        self.check(slot)

                with self.carrier.request("a"):
                    if mode == "wrap":
                        stream = self.carrier.wrap(source)()
                    elif mode == "manage":
                        stream = self.carrier.manage_stream(source())
                    else:
                        stream = source()
                    try:
                        self.assertEqual(await anext(stream), slot)
                        self.check(0)
                        with self.assertRaises(TimeoutError):
                            await anext(stream)
                    finally:
                        await stream.aclose()
                self.assertGreaterEqual(len(tasks), 2)
                self.assertEqual(len(set(tasks)), 1)
                self.check(0)

    async def test_parked_timeout_preserves_the_next_protocol_operation(self):
        for mode in ("wrap", "manage"):
            for operation in ("anext", "asend", "athrow", "aclose"):
                with self.subTest(mode=mode, operation=operation):
                    await self._resume_after_timeout(mode, operation)

    async def _resume_after_timeout(self, mode, operation):
        seen = []
        expired = asyncio.timeout(None)
        error = ValueError("from consumer")
        slot = int(mode == "wrap")

        async def source():
            try:
                async with expired:
                    try:
                        seen.append((yield self.check(slot)))
                    except ValueError as caught:
                        seen.append(caught)
                    except GeneratorExit:
                        seen.append("close")
                        await asyncio.sleep(0)
                        raise
                    await asyncio.sleep(0)
            except TimeoutError:
                self.check(slot)
                seen.append("timeout")
                if operation != "aclose":
                    yield "recovered"
            finally:
                self.check(slot)
                seen.append("finished")

        with self.carrier.request("a"):
            stream = (
                self.carrier.wrap(source)()
                if mode == "wrap"
                else self.carrier.manage_stream(source())
            )
            try:
                self.assertEqual(await anext(stream), slot)
                expired.reschedule(asyncio.get_running_loop().time())
                # Run the timer callback and the parked Task it wakes.
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertTrue(expired.expired())
                self.assertEqual(seen, [])
                self.check(0)
                if operation == "aclose":
                    await stream.aclose()
                    expected = "close"
                else:
                    if operation == "asend":
                        value, expected = await stream.asend(42), 42
                    elif operation == "athrow":
                        value, expected = await stream.athrow(error), error
                    else:
                        value, expected = await anext(stream), None
                    self.assertEqual(value, "recovered")
                    with self.assertRaises(StopAsyncIteration):
                        await anext(stream)
                self.assertEqual(seen, [expected, "timeout", "finished"])
                self.check(0)
            finally:
                await stream.aclose()

    async def test_protocol_and_close_share_a_task_across_consumers(self):
        for managed in (False, True):
            with self.subTest(managed=managed):
                tasks = []

                def record():
                    tasks.append(asyncio.current_task())
                    self.check(int(not managed))

                async def source():
                    record()
                    try:
                        value = yield 1
                        record()
                        try:
                            yield value
                        except ValueError:
                            record()
                            yield 3
                    finally:
                        record()

                with self.carrier.request("a"):
                    stream = (
                        self.carrier.manage_stream(source())
                        if managed
                        else self.carrier.wrap(source)()
                    )
                    try:
                        self.assertEqual(await asyncio.create_task(anext(stream)), 1)
                        self.assertEqual(await asyncio.create_task(stream.asend(2)), 2)
                        self.assertEqual(
                            await asyncio.create_task(stream.athrow(ValueError())), 3
                        )
                    finally:
                        await asyncio.create_task(stream.aclose())
                    self.assertEqual(len(tasks), 4)
                    self.assertEqual(len(set(tasks)), 1)
                    self.check(0)

    async def test_abandoned_returned_stream_finalizes_on_its_owner(self):
        finalized = asyncio.Event()
        owners = []
        timer = asyncio.timeout(None)

        async def source():
            owners.append(asyncio.current_task())
            try:
                async with timer:
                    yield self.check(1)
            finally:
                owners.append(asyncio.current_task())
                self.check(1)
                finalized.set()

        with self.carrier.request("a"):
            stream = self.carrier.wrap(lambda: source())()
            with self.assertRaises(TypeError):
                await stream.asend("before start")
            self.assertEqual(await anext(stream), 1)
        self.check(0)
        with self.assertRaisesRegex(AwError, "busy"):
            self.carrier.close()
        timer.reschedule(asyncio.get_running_loop().time())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertFalse(finalized.is_set())
        del stream
        await asyncio.wait_for(finalized.wait(), 1)
        await asyncio.wait_for(owners[0], 1)
        self.assertEqual(owners, [owners[0], owners[0]])
        self.check(0)

    async def test_cancellation_joins_an_orphan_finalizer(self):
        closing, release = asyncio.Event(), asyncio.Event()
        local = ContextVar("fixture", default=0)
        final = []

        async def inner():
            token = local.set(42)
            try:
                yield self.check(1)
            finally:
                closing.set()
                await release.wait()
                final.append((self.check(1), local.get()))
                local.reset(token)

        tool = self.carrier.wrap(lambda: inner())

        async def outer():
            stream = tool()
            yield await anext(stream)

        with self.carrier.request("a"):
            stream = self.carrier.manage_stream(outer())
            await anext(stream)
            cleanup = asyncio.create_task(stream.aclose())
            await asyncio.wait_for(closing.wait(), 2)
            cleanup.cancel()
            await asyncio.sleep(0)
            self.assertFalse(cleanup.done())
            self.check(0)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(cleanup, 2)
            self.assertEqual(final, [(1, 42)])
            self.assertEqual(local.get(), 0)

    async def test_stuck_finalizer_fences_dispatch_and_retains_the_mapping(self):
        closing, release, finished = (asyncio.Event() for _ in range(3))
        final = []

        async def inner():
            try:
                yield self.check(1)
            finally:
                closing.set()
                await release.wait()
                final.append(self.check(1))
                finished.set()

        tool = self.carrier.wrap(lambda: inner())

        async def public():
            stream = tool()
            yield await anext(stream)

        with self.carrier.request("a"), patch(
            "aw_sdk._tid_streams._CLEANUP_TIMEOUT", 0.05
        ):
            stream = self.carrier.manage_stream(public())
            await anext(stream)
            cleanup = asyncio.create_task(stream.aclose())
            try:
                await asyncio.wait_for(closing.wait(), 1)
                cleanup.cancel()
                with self.assertRaisesRegex(AwError, "cleanup_timeout"):
                    await asyncio.wait_for(cleanup, 1)
                self.assertFalse(finished.is_set())
                self.check(0)
                for action in (self.carrier.close, self.carrier.release_thread):
                    with self.assertRaisesRegex(AwError, "tid_carrier_busy"):
                        action()
                with self.assertRaisesRegex(AwError, "cleanup_fenced"):
                    self.carrier.wrap(lambda: self.fail("fenced tool ran"))()
            finally:
                release.set()
            await asyncio.wait_for(finished.wait(), 1)
            async with asyncio.timeout(1):
                while self.carrier._streams.jobs:
                    await asyncio.sleep(0)
            self.assertEqual(final, [1])
            self.check(0)
            self.carrier.close()
            self.assertEqual(self.row(), (0, 0))

    async def test_cancelled_public_pull_bounds_inline_finalization(self):
        await self._cancel_stuck_pull(managed=True)

    async def test_cancelled_direct_pull_bounds_inline_finalization(self):
        await self._cancel_stuck_pull(managed=False)

    async def _cancel_stuck_pull(self, *, managed):
        pulling, release, finished = (asyncio.Event() for _ in range(3))

        @self.carrier.wrap
        async def tool():
            try:
                pulling.set()
                await asyncio.Future()
                yield
            finally:
                await release.wait()
                self.check(2)
                finished.set()

        with self.carrier.request("b"), patch(
            "aw_sdk._tid_streams._CLEANUP_TIMEOUT", 0.05
        ):
            stream = tool()
            if managed:
                stream = self.carrier.manage_stream(stream)
            pull = asyncio.create_task(anext(stream))
            try:
                await asyncio.wait_for(pulling.wait(), 1)
                pull.cancel()
                with self.assertRaisesRegex(AwError, "cleanup_timeout"):
                    await asyncio.wait_for(pull, 1)
                self.check(0)
                with self.assertRaisesRegex(AwError, "tid_carrier_busy"):
                    self.carrier.close()
            finally:
                release.set()
            await asyncio.wait_for(finished.wait(), 1)
            async with asyncio.timeout(1):
                while self.carrier._streams.jobs:
                    await asyncio.sleep(0)
            self.check(0)
