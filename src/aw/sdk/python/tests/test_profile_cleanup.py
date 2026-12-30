"""Check request cleanup with busy application and cleanup workers."""

import asyncio
import gc
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from unittest.mock import AsyncMock, patch

from aw_sdk import AwError
from aw_sdk._profile_process import ProcessProfile
from aw_sdk._profile_stream import _Request
from aw_sdk.profile_source import ProfileSource
from profile_fixture import CONTINUE, MODULE, ProfileFixture, capability, document, target, tool_target


class ProfileCleanupTests(ProfileFixture):
    async def test_stalled_activation_loop_does_not_replay_a_timed_out_call(self) -> None:
        calls, errors = [], []
        self.module.run = lambda: calls.append("native")
        profile = await self.activate([target(MODULE)], AsyncMock(return_value=CONTINUE))

        def invoke():
            try:
                self.module.run()
            except AwError as error:
                errors.append(error.code)

        async with profile.request():
            thread = threading.Thread(target=copy_context().run, args=(invoke,))
            with patch.object(_Request, "wait_budget", return_value=0.05):
                thread.start()
                # A stalled loop cannot run even the first instruction of the Hook.
                thread.join(2)
            stalled = thread.is_alive()
            await asyncio.to_thread(thread.join, 1)
            self.assertFalse(stalled)
            self.assertEqual(errors, ["source_unavailable"])
        await self.drain_requests(profile)
        self.assertEqual(self.tasks[0].events, [])
        self.assertTrue(self.tasks[0].closed)
        async with profile.request():
            with patch.object(profile, "_sync", wraps=profile._sync) as dispatch:
                await asyncio.to_thread(self.module.run)
                self.assertEqual(dispatch.call_count, 1)
        self.assertEqual(calls, ["native"])

    async def test_timeout_after_task_creation_issues_no_late_hook(self) -> None:
        self.module.run = lambda: self.fail("native call ran after timeout")
        profile = await self.activate([target(MODULE)], AsyncMock(return_value=CONTINUE))
        session = profile._source.session(timeout_ms=100)
        loop = asyncio.get_running_loop()
        schedule = loop.call_soon_threadsafe
        timed_out = threading.Event()

        def enqueue(callback, *args, **kwargs):
            if getattr(callback, "__name__", "") == "dispatch":
                def pause():
                    callback(*args)
                    # Keep the new Task queued until its caller gives up.
                    timed_out.wait(2)

                return schedule(pause)
            return schedule(callback, *args, **kwargs)

        def invoke():
            try:
                self.module.run()
            finally:
                timed_out.set()

        async with profile.request(session):
            with patch.object(_Request, "wait_budget", return_value=0.05), \
                    patch.object(loop, "call_soon_threadsafe", enqueue):
                with self.assertRaisesRegex(AwError, "source_unavailable"):
                    await asyncio.to_thread(invoke)
        await session.close()
        self.assertEqual(self.tasks[0].events, [])
        self.assertFalse(session._active_calls)
        self.assertTrue(self.tasks[0].closed)

    async def test_only_an_optional_observation_can_lose_its_local_reply(self) -> None:
        spec = tool_target(call="sync")
        del spec["hooks"]["tool.before"]
        for availability, step, assurance, optional in (
            ("native_fallback", "$aw.observe", None, True),
            ("native_fallback", "record", "best_effort", True),
            ("native_fallback", "record", None, False),
            ("required", "$aw.observe", None, False),
            ("required", "record", "best_effort", False),
            ("required", "record", "enforce", False),
        ):
            route = {"event": "tool.after", "step": step, "budget_ms": 100, "on_error": "report"}
            if assurance:
                route["assurance"] = assurance
            calls = []
            value = {"native": True}

            def run(payload):
                calls.append(payload)
                return value

            async def handler(event, payload):
                if len(calls) == 1:
                    await asyncio.Event().wait()
                if len(calls) == 2:
                    raise AwError("source_unavailable")
                return CONTINUE

            self.module.run = run
            if assurance == "enforce":
                route.update(on_error="withhold_result", replace_result=True)
            profile = await self.activate([spec], handler, availability=availability, routes=[route])
            async with profile.request():
                self.assertIsNone(profile.last_bridge_code)
                with patch.object(_Request, "wait_budget", return_value=0.2):
                    if optional:
                        self.assertIs(await asyncio.to_thread(self.module.run, {}), value)
                        self.assertEqual(profile.last_bridge_code, "source_unavailable")
                    else:
                        with self.assertRaisesRegex(AwError, "source_unavailable") as caught:
                            await asyncio.to_thread(self.module.run, {})
                        self.assertTrue(caught.exception.tool_executed)
                        self.assertIsNone(profile.last_bridge_code)
                # An explicit Hook failure never authorizes local fallback.
                with self.assertRaises(AwError) as caught:
                    await asyncio.to_thread(self.module.run, {})
                self.assertTrue(caught.exception.tool_executed)
                self.assertEqual(await asyncio.to_thread(self.module.run, {}), value)
                self.assertEqual(len(calls), 3)
            await profile.teardown()

    async def test_default_session_end_timeout_keeps_the_native_result(self) -> None:
        value = object()
        self.module.run = lambda: value
        spec = target(MODULE, hooks={"session.end": capability()})

        async def handler(event, payload):
            await asyncio.Event().wait()

        profile = await self.activate([spec], handler, availability="native_fallback")
        async with profile.request():
            with patch.object(_Request, "wait_budget", return_value=0.2):
                self.assertIs(await asyncio.to_thread(self.module.run), value)
            self.assertEqual(profile.last_bridge_code, "source_unavailable")

    async def test_wait_budget_only_includes_the_current_target_phase(self) -> None:
        self.module.run = lambda: None
        spec = target(MODULE, hooks={"session.start": capability(), "session.end": capability()})
        routes = [{"event": event, "step": "$aw.observe", "on_error": "report", "budget_ms": ms}
                  for event, ms in (("session.start", 100), ("session.end", 1800))]
        profile = await self.activate([spec], AsyncMock(return_value=CONTINUE), routes=routes)
        async with profile.request() as session:
            request = _Request(session)
            self.assertEqual(request.wait_budget(300, spec["hooks"], False), 2.7)
            self.assertEqual(request.wait_budget(300, spec["hooks"], True), 4.4)
            self.assertEqual(request.wait_budget(300, {"session.start": capability()}, True), 1.6)

    async def test_cooperative_scope_expires_before_the_loop_accepts_it(self) -> None:
        calls, errors = [], []
        self.module.run = lambda: calls.append("native")
        profile = ProcessProfile.probe(document(target(MODULE)))
        profile.cooperative = True
        self.addAsyncCleanup(profile.teardown)
        profile.install()
        profile.verify()
        await profile.activate(
            self.fake_language(profile, AsyncMock(return_value=CONTINUE), None), timeout_ms=100,
        )

        def invoke():
            try:
                self.module.run()
            except AwError as error:
                errors.append(error.code)

        thread = threading.Thread(target=invoke)
        thread.start()
        thread.join(3)
        stalled = thread.is_alive()
        await asyncio.to_thread(thread.join, 1)
        self.assertFalse(stalled)
        self.assertEqual(errors, ["source_unavailable"])
        self.assertEqual(self.tasks, [])
        await asyncio.to_thread(self.module.run)
        self.assertEqual(calls, ["native"])

    async def test_expired_hook_keeps_its_request_until_cancelled(self) -> None:
        cancelled = asyncio.Event()
        resume = asyncio.Event()
        calls = []
        self.module.run = lambda: calls.append("native")

        async def handler(event, payload):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await resume.wait()
                raise

        profile = await self.activate([target(MODULE)], handler)
        session = profile._source.session(timeout_ms=100)
        try:
            async with profile.request(session):
                with patch.object(_Request, "wait_budget", return_value=0.2):
                    with self.assertRaisesRegex(AwError, "source_unavailable"):
                        await asyncio.wait_for(asyncio.to_thread(self.module.run), 2)
            await asyncio.wait_for(cancelled.wait(), 1)
            with self.assertRaisesRegex(AwError, "source_close_pending"):
                await session.close()
            self.assertFalse(self.tasks[0].closed)
        finally:
            resume.set()
            await session.close(timeout_ms=2000)
        await self.drain_requests(profile)
        self.assertTrue(self.tasks[0].closed)
        self.assertEqual(calls, [])

    async def test_stopped_loop_after_native_return_keeps_execution_marker(self) -> None:
        calls = []

        def native():
            calls.append("native")
            loop.is_running.return_value = False

        self.module.run = native
        spec = target(MODULE, hooks={"session.end": capability()})
        profile = await self.activate([spec], AsyncMock(return_value=CONTINUE))
        async with profile.request():
            with patch.object(profile, "_loop", wraps=profile._loop) as loop:
                with self.assertRaisesRegex(AwError, "source_unavailable") as caught:
                    await asyncio.to_thread(self.module.run)
        self.assertTrue(caught.exception.tool_executed)
        self.assertEqual(calls, ["native"])

    async def test_missing_after_reply_marks_the_call_as_executed(self) -> None:
        calls = []
        self.module.run = lambda: calls.append("native")

        async def handler(event, payload):
            await asyncio.Event().wait()

        spec = target(MODULE, hooks={"session.end": capability()})
        profile = await self.activate([spec], handler)
        async with profile.request():
            with patch.object(_Request, "wait_budget", return_value=0.2):
                with self.assertRaisesRegex(AwError, "source_unavailable") as caught:
                    await asyncio.wait_for(asyncio.to_thread(self.module.run), 2)
        self.assertTrue(caught.exception.tool_executed)
        await self.drain_requests(profile)
        self.assertEqual(calls, ["native"])

    async def activate_stream(self, stream):
        self.module.stream = stream
        spec = target(MODULE, "stream", call="sync_iter")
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
