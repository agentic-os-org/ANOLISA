"""Verify lazy-result cleanup preserves cancellation and process interrupts."""

import asyncio
from contextlib import nullcontext
import unittest

from aw_sdk._source_helpers import aclose_lazy_result
from aw_sdk._source_mutation import deliver_strict_result


class TestAcloseCancellation(unittest.IsolatedAsyncioTestCase):
    async def test_deliver_strict_result_preserves_cancellation_during_aclose(self) -> None:
        entered = asyncio.Event()

        async def gen():
            try:
                yield 1
            finally:
                entered.set()
                await asyncio.Event().wait()

        stream = gen()
        await anext(stream)
        task = asyncio.create_task(
            deliver_strict_result(
                stream,
                snapshot={},
                call_id="demo",
                native_step=nullcontext,
                observe_result=None,
                extract_result=None,
                apply_result=None,
                snapshot_result=None,
                buffer_stream=True,
                max_stream_items=1,
                max_stream_bytes=32,
            )
        )
        try:
            async with asyncio.timeout(2):
                await entered.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        finally:
            if not task.done():
                task.cancel()
                try:
                    await asyncio.wait_for(task, timeout=1)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
        self.assertTrue(task.cancelled())

    async def test_async_closer_preserves_control_flow_and_suppresses_regular_exception(
        self,
    ) -> None:
        class FailingAsyncCloser:
            def __init__(self, error: BaseException) -> None:
                self.error = error

            async def aclose(self) -> None:
                raise self.error

        for error_type in (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
            with self.subTest(error_type=error_type):
                with self.assertRaises(error_type):
                    await aclose_lazy_result(FailingAsyncCloser(error_type("interrupted")))

        await aclose_lazy_result(FailingAsyncCloser(RuntimeError("boom")))

    async def test_sync_fallback_preserves_control_flow_exceptions(self) -> None:
        class FailingCloser:
            def __init__(self, error: BaseException) -> None:
                self.error = error

            def close(self) -> None:
                raise self.error

        for error_type in (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
            with self.subTest(error_type=error_type):
                with self.assertRaises(error_type):
                    await aclose_lazy_result(FailingCloser(error_type("interrupted")))

        await aclose_lazy_result(FailingCloser(RuntimeError("boom")))
