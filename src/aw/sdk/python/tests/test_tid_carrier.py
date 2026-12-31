"""Read the shared ABI from a second mapping while real tool executions interleave."""

import asyncio
from collections.abc import AsyncGenerator, Generator
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, ContextVar
import errno
from functools import wraps
import inspect
import json
import os
import subprocess
import sys
import threading
from unittest.mock import patch

from tid_carrier_fixture import CarrierCase
from aw_sdk import AwError
from aw_sdk.tid_carrier import TidCarrier


class CarrierTests(CarrierCase):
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

    def test_revocation_with_reused_inode_and_ctime(self):
        data = json.loads(self.registry.read_bytes())
        with patch("os.fstat", return_value=self.registry.stat()):
            self.assertEqual(self.resolver.resolve("a"), 1)
            data["sessions"]["a"]["active"] = False
            replacement = self.registry.with_suffix(".new")
            replacement.write_text(json.dumps(data))
            replacement.chmod(0o600)
            replacement.replace(self.registry)
            with self.assertRaisesRegex(AwError, "tid_carrier_session_unbound"):
                self.resolver.resolve("a")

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
        async def tool(slot, *, context="", enter="", invoke=""):
            self.check(slot)
            entered[slot - 1].set()
            await resume.wait()
            self.check(slot)
            await asyncio.to_thread(self.check, slot)
            await asyncio.get_running_loop().run_in_executor(pool, self.check, slot)
            self.check(slot)
            return context, enter, invoke

        async def request(session, slot):
            with self.carrier.request(session):
                self.assertEqual(
                    await tool(slot=slot, context="c", enter="e", invoke="i"),
                    ("c", "e", "i"),
                )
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

    async def test_child_tasks_inherit_the_active_step(self):
        self.carrier.install_executor()
        marker = ContextVar("marker", default="unset")

        async def child(slot):
            self.check(slot)
            await asyncio.sleep(0)
            self.assertEqual(await asyncio.to_thread(self.check, slot), slot)
            self.check(slot)
            return marker.get()

        @self.carrier.wrap
        async def tool(slot):
            self.assertEqual(
                await asyncio.gather(child(slot), child(slot)), ["parent"] * 2
            )
            async with asyncio.TaskGroup() as group:
                task = group.create_task(child(slot), name="child", context=Context())
            self.assertEqual((task.get_name(), task.result()), ("child", "unset"))
            await asyncio.wait_for(asyncio.create_task(child(slot)), timeout=1)

        async def request(session, slot):
            marker.set("parent")
            with self.carrier.request(session):
                await asyncio.gather(tool(slot), child(0))
            self.check(0)

        await asyncio.gather(request("a", 1), request("b", 2))

    async def test_child_task_result_preserves_awaitable_identity(self):
        loop = asyncio.get_running_loop()
        factories = [None]
        if hasattr(asyncio, "eager_task_factory"):
            factories.append(asyncio.eager_task_factory)

        async def identity(value):
            self.check(1)
            return value

        async def tool():
            future = loop.create_future()
            with self.assertRaises(TypeError):
                asyncio.create_task(future)
            task = asyncio.create_task(asyncio.sleep(0))
            returned = await asyncio.create_task(identity(future))
            self.assertIs(returned, future)
            self.assertFalse(returned.done())
            self.assertTrue(returned.cancel())
            self.assertTrue(future.cancelled())
            returned = await asyncio.create_task(identity(task))
            self.assertIs(returned, task)
            await returned
            self.assertTrue(task.done())

        for factory in factories:
            with self.subTest(factory=factory):
                loop.set_task_factory(factory)
                carrier = TidCarrier.from_mmap_file(self.path, self.resolver)
                try:
                    carrier.install_executor()
                    with carrier.request("a"):
                        await carrier.wrap(tool)()
                finally:
                    carrier.close()
                    loop.set_task_factory(None)

    async def test_child_lifetime_and_factory_delegation(self):
        loop = asyncio.get_running_loop()
        original = loop.run_in_executor
        created = []
        reject = False

        def prior(loop, coro, **kwargs):
            nonlocal reject
            self.check(0)
            if reject:
                reject = False
                raise ValueError("factory rejected task")
            created.append(coro)
            if asyncio.isfuture(coro):
                return coro
            return asyncio.Task(coro, loop=loop, **kwargs)

        loop.set_task_factory(prior)
        self.addCleanup(loop.set_task_factory, None)
        self.carrier.install_executor()
        installed = loop.get_task_factory()
        self.carrier.install_executor()
        self.assertIs(installed, loop.get_task_factory())
        harness = asyncio.sleep(0)
        await loop.create_task(harness)
        self.assertIs(created.pop(), harness)

        async def detached():
            await asyncio.sleep(0)
            self.carrier.wrap(lambda: self.check(1))()
            return (self.check(1) for _ in range(1))

        @self.carrier.wrap
        async def launch(coro):
            return [loop.create_task(coro, context=Context())]

        with self.carrier.request("a"):
            (task,) = await launch(detached())
            with self.assertRaisesRegex(AwError, "tid_carrier_busy"):
                self.carrier.close()
            result = await task
            self.assertEqual(list(result), [1])

            cancelled = detached()
            (task,) = await launch(cancelled)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertIsNone(cancelled.cr_frame)

            finalized = []

            async def primed():
                try:
                    await asyncio.sleep(0)
                finally:
                    finalized.append(self.check(1))

            coroutine = primed()
            coroutine.send(None)
            (task,) = await launch(coroutine)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(finalized, [1])

            future = loop.create_future()
            (accepted,) = await launch(future)
            self.assertIs(accepted, future)
            self.assertIs(created.pop(), future)
            future.cancel()
            with self.assertRaises(TypeError):
                await launch(42)
            reject = True
            declined = detached()
            with self.assertRaisesRegex(ValueError, "factory rejected task"):
                await launch(declined)
            self.assertIsNone(declined.cr_frame)

        self.carrier.close()
        self.assertIs(loop.get_task_factory(), prior)
        self.assertEqual(loop.run_in_executor, original)

    async def test_foreign_loop_hooks_and_replacement(self):
        loop = asyncio.get_running_loop()
        original = loop.run_in_executor

        def foreign(*args, **kwargs):
            self.fail("foreign hook executed")

        foreign._aw_tid_carrier = object()
        for hook in ("factory", "executor"):
            with self.subTest(hook=hook):
                if hook == "factory":
                    loop.set_task_factory(foreign)
                else:
                    loop.run_in_executor = foreign
                try:
                    with self.assertRaisesRegex(AwError, "tid_carrier_executor_in_use"):
                        self.carrier.install_executor()
                    self.assertFalse(self.carrier._loops)
                finally:
                    loop.set_task_factory(None)
                    loop.run_in_executor = original

        def application_hook(*args, **kwargs):
            self.fail("application hook executed during ownership check")

        for hook in ("factory", "executor"):
            with self.subTest(replaced=hook):
                carrier = TidCarrier.from_mmap_file(self.path, self.resolver)
                try:
                    carrier.install_executor()
                    if hook == "factory":
                        loop.set_task_factory(application_hook)
                    else:
                        loop.run_in_executor = application_hook
                    with self.assertRaisesRegex(AwError, "tid_carrier_executor_in_use"):
                        carrier.install_executor()
                    carrier.close()
                    self.assertIs(
                        loop.get_task_factory(),
                        application_hook if hook == "factory" else None,
                    )
                    self.assertIs(
                        loop.run_in_executor,
                        application_hook if hook == "executor" else original,
                    )
                finally:
                    carrier.close()
                    loop.set_task_factory(None)
                    loop.run_in_executor = original
        self.carrier.install_executor()
        loop.set_task_factory(foreign)
        loop.run_in_executor = foreign
        try:
            self.carrier.close()
            self.assertIs(loop.get_task_factory(), foreign)
            self.assertIs(loop.run_in_executor, foreign)
        finally:
            loop.set_task_factory(None)
            loop.run_in_executor = original

    async def test_shared_context_child_task_isolation(self):
        loop = asyncio.get_running_loop()
        self.carrier.install_executor()
        shared = Context()
        app_var = ContextVar("app_var", default="init")
        entered_a, entered_b = asyncio.Event(), asyncio.Event()
        release_a, release_b = asyncio.Event(), asyncio.Event()

        async def child(slot, entered, release, tag):
            self.check(slot)
            app_var.set(tag)
            entered.set()
            await release.wait()
            self.check(slot)
            self.carrier.wrap(lambda: self.check(slot))()
            await asyncio.to_thread(self.check, slot)
            return app_var.get()

        @self.carrier.wrap
        async def spawn(coro):
            return loop.create_task(coro, context=shared)

        with self.carrier.request("a"):
            task_a = await spawn(child(1, entered_a, release_a, "from-a"))
        await entered_a.wait()
        self.assertEqual(shared.get(self.carrier._request, 0), 0)
        self.assertEqual(await loop.create_task(asyncio.to_thread(self.check, 0), context=shared), 0)
        with self.carrier.request("b"):
            task_b = await spawn(child(2, entered_b, release_b, "from-b"))
        await entered_b.wait()
        self.assertEqual(shared.get(self.carrier._request, 0), 0)
        release_a.set()
        self.assertEqual(await task_a, "from-b")
        self.assertEqual(shared.get(self.carrier._request, 0), 0)
        release_b.set()
        self.assertEqual(await task_b, "from-b")
        self.assertEqual(shared.get(self.carrier._request, 0), 0)
        self.assertEqual(shared.get(self.carrier._streams.owners, ()), ())
