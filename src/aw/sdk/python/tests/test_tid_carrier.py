"""Read the shared ABI from a second mapping while real tool executions interleave."""

import asyncio
from collections.abc import AsyncGenerator, Generator
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
import errno
from functools import wraps
import inspect
import json
import mmap
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from aw_sdk import AwError
from aw_sdk.tid_carrier import SessionSlotResolver, TidCarrier, SLOTS, STRIDE


class CarrierTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "table"
        self.registry = root / "registry"
        self.registry.write_text(
            json.dumps(
                {
                    "version": "aw-sec-session-registry/v1alpha1",
                    "next_slot": 3,
                    "sessions": {
                        k: {"slot": i, "active": True}
                        for i, k in enumerate(("a", "b"), 1)
                    },
                }
            )
        )
        self.registry.chmod(0o600)
        self.path.write_bytes(bytes(SLOTS * STRIDE))
        self.path.chmod(0o600)
        with self.path.open("rb") as file:
            self.view = self.enterContext(
                mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ)
            )
        self.resolver = SessionSlotResolver(self.registry)
        self.carrier = TidCarrier.from_mmap_file(
            self.path, self.resolver, translate_eperm=True
        )
        self.addCleanup(self.carrier.close)

    def row(self):
        tid = threading.get_native_id()
        return struct.unpack_from("=QQ", self.view, tid % SLOTS * STRIDE)

    def check(self, slot):
        owner, state = self.row()
        self.assertEqual(state, (slot << 32) | int(bool(slot)))
        if slot:
            self.assertEqual(owner, (os.getpid() << 32) | threading.get_native_id())
        return slot

    def test_only_an_issued_wrapper_is_idempotent(self):
        original = self.carrier.wrap(lambda: self.check(1))

        @wraps(original)
        def decorated():
            self.check(1)
            return original()

        wrapper = self.carrier.wrap(decorated)
        self.assertIsNot(wrapper, decorated)
        self.assertIs(self.carrier.wrap(wrapper), wrapper)
        with self.carrier.request("a"):
            self.assertEqual(wrapper(), 1)
        self.check(0)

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

    def test_cold_import(self):
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import aw_sdk, sys; "
                "assert not {'ctypes','mmap','aw_sdk.tid_carrier'} & sys.modules.keys()",
            ],
            check=True,
            timeout=5,
        )

    async def test_interleaved_coroutines_and_workers(self):
        self.carrier.install_executor()
        default_submit = asyncio.get_running_loop().run_in_executor
        self.carrier.install_executor()
        self.assertIs(asyncio.get_running_loop().run_in_executor, default_submit)
        pool = self.enterContext(ThreadPoolExecutor(2))
        entered = [asyncio.Event(), asyncio.Event()]
        resume = asyncio.Event()

        @self.carrier.wrap
        async def tool(slot):
            self.check(slot)
            entered[slot - 1].set()
            await resume.wait()
            self.check(slot)
            await asyncio.to_thread(self.check, slot)
            await asyncio.get_running_loop().run_in_executor(pool, self.check, slot)
            self.check(slot)

        async def request(session, slot):
            with self.carrier.request(session):
                await tool(slot=slot)
                self.check(0)

        tasks = [
            asyncio.create_task(request(session, i))
            for i, session in enumerate("ab", 1)
        ]
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered)), 2)
        self.check(0)
        resume.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        await asyncio.get_running_loop().run_in_executor(pool, self.check, 0)

    async def test_generator_steps_and_finalizers(self):
        seen = []

        @self.carrier.wrap
        def sync():
            try:
                self.check(1)
                seen.append((yield 11))
                self.check(1)
                try:
                    yield 12
                except ValueError:
                    self.check(1)
                    yield 13
            finally:
                seen.append(self.check(1))

        async def suspend():
            snapshots = []
            asyncio.get_running_loop().call_soon(
                lambda: snapshots.append(self.row()[1])
            )
            await asyncio.sleep(0)
            self.assertEqual(snapshots, [0])
            self.check(1)

        @self.carrier.wrap
        async def asynchronous():
            try:
                await suspend()
                seen.append((yield 21))
                try:
                    yield 22
                except ValueError:
                    await suspend()
                    yield 23
            finally:
                await suspend()
                seen.append(self.check(1))

        self.assertTrue(inspect.isgeneratorfunction(sync))
        self.assertTrue(inspect.isasyncgenfunction(asynchronous))
        with self.carrier.request("a"):
            one = sync()
            self.assertEqual(next(one), 11)
            self.check(0)
            self.assertEqual(one.send(101), 12)
            self.assertEqual(one.throw(ValueError()), 13)
            one.close()
            self.check(0)
            two = asynchronous()
            self.assertEqual(await anext(two), 21)
            self.check(0)
            self.assertEqual(await two.asend(102), 22)
            self.assertEqual(await two.athrow(ValueError()), 23)
            await two.aclose()
            self.check(0)
        self.assertEqual(seen, [101, 1, 102, 1])

    async def test_coroutine_cancel_and_nested_eperm(self):
        pending = asyncio.Event()
        finished = []

        @self.carrier.wrap
        async def slow():
            pending.set()
            try:
                await asyncio.sleep(10)
            finally:
                finished.append(self.check(2))

        with self.carrier.request("b"):
            task = asyncio.create_task(slow())
            await asyncio.wait_for(pending.wait(), 2)
            self.check(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(finished, [2])

        @self.carrier.wrap
        def denied(number):
            self.check(1)
            raise PermissionError(number, "fixture")

        with self.carrier.request("a"):
            with self.assertRaisesRegex(AwError, "tid_carrier_policy_denied"):
                denied(errno.EPERM)
            with self.assertRaises(PermissionError):
                denied(errno.EACCES)
        self.check(0)

    async def test_sync_tool_returning_custom_awaitable(self):
        check = self.check

        class Immediate:
            def __await__(self):
                check(1)
                return iter(())

        with self.carrier.request("a"):
            await self.carrier.wrap(Immediate)()
        self.check(0)

    async def test_deferred_protocol_streams_keep_their_original_slot(self):
        check = self.check
        finalized = []

        class SyncStream(Generator):
            def send(self, value):
                return check(1)

            def throw(self, error, *args):
                raise error

            def close(self):
                finalized.append(check(1))

        class AsyncStream(AsyncGenerator):
            async def asend(self, value):
                check(1)
                await asyncio.sleep(0)
                return check(1)

            async def athrow(self, error, *args):
                raise error

            async def aclose(self):
                await asyncio.sleep(0)
                finalized.append(check(1))

        async def deferred(stream):
            check(1)
            await asyncio.sleep(0)
            check(1)
            return stream

        tool = self.carrier.wrap(lambda stream: deferred(stream))
        with self.carrier.request("a"):
            first, second = await tool(SyncStream()), await tool(AsyncStream())
        with self.carrier.request("b"):
            for _ in range(2):
                self.assertEqual(next(first), 1)
                self.check(0)
                self.assertEqual(await anext(second), 1)
                self.check(0)
            first.close()
            self.check(0)
            await second.aclose()
            self.check(0)
        # A deferred factory may hand back an already-open stream. An explicit
        # close must reach its finalizer even before the wrapper's first pull.
        with self.carrier.request("a"):
            (await tool(SyncStream())).close()
            await (await tool(AsyncStream())).aclose()
        self.check(0)
        self.assertEqual(finalized, [1, 1, 1, 1])

    def test_coroutine_close_and_shared_owner(self):
        final = []

        @self.carrier.wrap
        async def tool():
            try:
                self.check(1)
                await asyncio.sleep(0)
            finally:
                final.append(self.check(1))

        with self.carrier.request("a"):
            coro = tool()
            self.assertIsNone(coro.send(None))
            self.check(0)
            coro.close()
            self.assertEqual(final, [1])
            with self.path.open("r+b") as source:
                other = TidCarrier.from_fd(source.fileno(), self.resolver)
            try:
                with other.request("a"), self.assertRaisesRegex(
                    AwError, "slot_collision"
                ):
                    other.wrap(lambda: self.fail("unowned tool ran"))()
            finally:
                other.close()
        self.check(0)

    def test_collision_reclaim_and_explicit_release(self):
        # Force two distinct live threads into the same ABI bucket.
        ready = threading.Event()
        finish = threading.Event()
        with patch("threading.get_native_id", return_value=17):
            check = self.carrier.wrap(lambda: self.check(1))

            def hold():
                with self.carrier.request("a"):
                    check()
                ready.set()
                finish.wait(3)

            thread = threading.Thread(target=hold)
            thread.start()
            try:
                self.assertTrue(ready.wait(2))
                with self.carrier.request("a"), self.assertRaisesRegex(
                    AwError, "slot_collision"
                ):
                    check()
            finally:
                finish.set()
                thread.join(2)
            self.assertFalse(thread.is_alive())
            with self.carrier.request("a"):
                check()
            self.carrier.release_thread()
            self.assertEqual(self.row(), (0, 0))

    def test_fork_rejects_inherited_mapping(self):
        @self.carrier.wrap
        def fork():
            child = os.fork()
            if child == 0:
                for action in (
                    self.carrier.close,
                    self.carrier.release_thread,
                    self.carrier.wrap(lambda: None),
                ):
                    try:
                        action()
                    except AwError as error:
                        if error.code != "tid_carrier_forked":
                            os._exit(1)
                    else:
                        os._exit(2)
                os._exit(0)
            self.assertEqual(os.waitpid(child, 0)[1], 0)
            self.check(1)

        with self.carrier.request("a"):
            fork()
        self.check(0)

    def test_registry_refresh_and_file_permissions(self):
        self.assertEqual(self.resolver.resolve("a"), 1)
        with self.assertRaisesRegex(AwError, "binding_mismatch"):
            self.resolver.resolve("a", cwd="/other-workspace")
        data = json.loads(self.registry.read_text())
        data["sessions"]["a"]["active"] = False
        data["sessions"]["new"] = {"active": True, "slot": 3}
        data["next_slot"] = 4
        replacement = self.registry.with_suffix(".tmp")
        replacement.write_text(json.dumps(data))
        replacement.chmod(0o600)
        replacement.replace(self.registry)
        self.assertEqual(self.resolver.resolve("new"), 3)
        with self.assertRaisesRegex(AwError, "session_unbound"):
            self.resolver.resolve("a")
        self.registry.chmod(0o644)
        with self.assertRaisesRegex(AwError, "private_file"):
            self.resolver.resolve("new")
        link = self.path.with_suffix(".link")
        link.symlink_to(self.path)
        with self.assertRaises(OSError):
            TidCarrier.from_mmap_file(link, self.resolver)
