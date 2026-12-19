"""Check request cleanup with busy application and cleanup workers."""

import asyncio
import gc
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from unittest.mock import AsyncMock

from aw_sdk.profile_source import ProfileSource
from test_profile_eval import capability, document
from test_profile_source import CONTINUE, ProfileFixture, tool_target


class ProfileCleanupTests(ProfileFixture):
    async def activate_stream(self, stream):
        self.module.stream = stream
        spec = tool_target("stream", call="sync_iter")
        spec.update(hooks={"session.start": capability()}, fields={})
        profile = ProfileSource.probe(document(spec))
        self.addAsyncCleanup(profile.teardown)
        profile.install()
        profile.verify()
        await profile.activate(
            self.fake_language(profile, AsyncMock(return_value=CONTINUE), None),
            timeout_ms=1500,
        )
        return profile

    async def test_sync_stream_closes_while_default_pool_waits_for_it(self) -> None:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        released = threading.Event()
        waiting = asyncio.Event()
        closed = []

        def stream():
            try:
                yield "first"
            finally:
                closed.append(self.tasks[-1].closed)
                released.set()

        def wait_for_resource():
            loop.call_soon_threadsafe(waiting.set)
            return released.wait(3)

        profile = await self.activate_stream(stream)
        try:
            async with profile.request() as session:
                chunks = self.module.stream()
                self.assertEqual(await asyncio.to_thread(next, chunks), "first")
                waiter = loop.run_in_executor(None, wait_for_resource)
                await asyncio.wait_for(waiting.wait(), 1)
            self.assertTrue(await waiter)
            await self.drain_requests(profile)
            self.assertTrue(session.task.closed)
            self.assertEqual(closed, [False])
        finally:
            released.set()

    async def test_dropped_iterator_releases_request_before_pool_resumes(self) -> None:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        waiting = asyncio.Event()
        release = threading.Event()
        marker = ContextVar("marker", default="outside")
        closed = []

        def stream():
            try:
                yield "first"
            finally:
                closed.append(marker.get())

        def block_worker():
            loop.call_soon_threadsafe(waiting.set)
            return release.wait(5)

        profile = await self.activate_stream(stream)
        worker = loop.run_in_executor(None, block_worker)
        reader = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(reader.shutdown)
        try:
            await asyncio.wait_for(waiting.wait(), 1)
            # Start the application thread outside the request so only
            # the explicit copy below carries the reader's context.
            await loop.run_in_executor(reader, lambda: None)
            async with profile.request():
                request = weakref.ref(profile._request_context.get())
                chunks = self.module.stream()
                token = marker.set("reader")
                try:
                    first = await loop.run_in_executor(reader, copy_context().run, next, chunks)
                    self.assertEqual(first, "first")
                finally:
                    marker.reset(token)
                # Let the worker release its argument before dropping the last
                # reference here, while the request is still active.
                await loop.run_in_executor(reader, lambda: None)
                del chunks
                await asyncio.sleep(0)
            await self.drain_requests(profile)
            gc.collect()
            self.assertFalse(worker.done())
            self.assertIsNone(request())
            self.assertEqual(closed, ["reader"])
        finally:
            release.set()
        self.assertTrue(await worker)
        await asyncio.to_thread(lambda: None)
        self.assertEqual(closed, ["reader"])

    async def test_slow_close_does_not_serialize_unrelated_requests(self) -> None:
        loop = asyncio.get_running_loop()
        closing = asyncio.Event()
        release = threading.Event()
        closed = []

        def stream(index):
            try:
                yield index
            finally:
                if index == 1:
                    loop.call_soon_threadsafe(closing.set)
                    release.wait(3)
                closed.append(index)

        profile = await self.activate_stream(stream)

        async def serve(index):
            active = profile._requests.copy()
            async with profile.request() as session:
                chunks = self.module.stream(index)
                self.assertEqual(await asyncio.to_thread(next, chunks), index)
            await self.drain_requests(profile, exclude=active)
            self.assertTrue(session.task.closed)

        first = asyncio.create_task(serve(1))
        try:
            await asyncio.wait_for(closing.wait(), 1)
            await asyncio.wait_for(serve(2), 1)
            self.assertEqual(closed, [2])
        finally:
            release.set()
            await first
        self.assertEqual(closed, [2, 1])
