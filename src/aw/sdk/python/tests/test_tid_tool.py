"""Exercise tool admission through the public SDK Task and a shared ABI mapping."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
import errno
import json
from pathlib import Path
from runpy import run_path
import threading
from unittest.mock import patch

from aw_sdk import AwError, Instance, Task
from aw_sdk.scope_watch import ScopeWatch
from tid_carrier_fixture import CarrierCase


class ToolTests(CarrierCase):
    async def asyncSetUp(self):
        self.instance = Instance(
            endpoint="unused",
            target="app",
            capabilities={"adapter": "sdk"},
            availability="required",
            install=lambda _: True,
        )
        self.instance.connection = {"identity": {}, "handle": {"binding": {"instance_id": "root"}}}
        self.instance.state = "ready"
        self.tasks = {}
        self.data = json.loads(self.registry.read_text())
        for session, row in self.data["sessions"].items():
            cwd = self.path.parent / session
            cwd.mkdir()
            with patch.object(Task, "call", side_effect=[{"instance_id": "scope-" + session}, {}, {}]):
                task = await self.instance.task(cwd=str(cwd))
            self.tasks[session] = task
            row.update(
                cwd=task.cwd,
                adapter="sdk",
                binding_id="app",
                instance_id="root",
                session_epoch="epoch-" + session,
            )
        self.publish()

    def publish(self):
        temp = self.registry.with_suffix(".new")
        temp.write_text(json.dumps(self.data))
        temp.chmod(0o600)
        temp.replace(self.registry)

    def run_a(self, function, *args, **kwargs):
        return self.carrier.run_tool(self.tasks["a"], "a", "epoch-a", function, *args, **kwargs)

    def test_sync_nesting_exceptions_and_argument_names(self):
        def nested(*, task, session_id):
            self.check(1)
            self.assertEqual((task, session_id), ("input", "text"))
            self.carrier.run_tool(self.tasks["b"], "b", "epoch-b", self.check, 2)
            self.check(1)
            raise LookupError("tool failed")

        with self.assertRaisesRegex(LookupError, "tool failed"):
            self.run_a(nested, task="input", session_id="text")
        self.check(0)
        self.assertEqual(self.run_a(self.check, 1), 1)

    def test_identity_and_live_registry_are_required_at_every_call(self):
        self.run_a(self.check, 1)
        row = self.data["sessions"]["a"]
        for field in ("cwd", "adapter", "binding_id", "instance_id", "session_epoch"):
            with self.subTest(field=field), patch.dict(row, {field: "other"}):
                self.publish()
                with self.assertRaisesRegex(AwError, "tid_carrier_binding_mismatch"):
                    self.run_a(self.fail)
        for changes in ({"active": False}, {"pending": True}):
            with self.subTest(changes=changes), patch.dict(row, changes):
                self.publish()
                with self.assertRaisesRegex(AwError, "tid_carrier_session_unbound"):
                    self.run_a(self.fail)
        self.publish()
        for epoch in (None, "", " "):
            with self.assertRaisesRegex(AwError, "tid_carrier_binding_mismatch"):
                self.carrier.run_tool(self.tasks["a"], "a", epoch, self.fail)
        self.registry.unlink()
        with self.assertRaisesRegex(AwError, "tid_carrier_session_unbound"):
            self.run_a(self.fail)
        self.check(0)

    def test_fallback_closed_and_retired_scopes_never_run(self):
        task = self.tasks["a"]
        watch = ScopeWatch(task, None, None)
        watch.error = AwError("lost")
        for field, value in (
            ("fallback", True), ("closed", True), ("binding", None),
            ("connection_error", AwError("lost")), ("connection", dict(task.connection)),
            ("_acknowledged", False), ("watch", watch),
        ):
            with self.subTest(field=field), patch.object(task, field, value):
                with self.assertRaisesRegex(AwError, "tid_carrier_session_unacknowledged"):
                    self.run_a(self.fail)
        self.instance.tasks.remove(task)
        with self.assertRaisesRegex(AwError, "tid_carrier_session_unacknowledged"):
            self.run_a(self.fail)
        self.check(0)

    async def test_lost_release_cannot_readmit_tools(self):
        lost = AwError("lost", unavailable=True, request_sent=True)
        with patch("aw_sdk.client.rpc", side_effect=lost), self.assertRaisesRegex(AwError, "lost"):
            await self.tasks["a"].close()
        with self.assertRaisesRegex(AwError, "tid_carrier_session_unacknowledged"):
            self.run_a(self.fail)
        self.check(0)

    async def test_deferred_async_body_rechecks_admission(self):
        async def never():
            self.fail()

        pending = self.run_a(never)
        self.data["sessions"]["a"]["active"] = False
        self.publish()
        with self.assertRaisesRegex(AwError, "tid_carrier_session_unbound"):
            await pending
        self.check(0)

    async def test_interleaved_tools_reuse_a_lazily_created_pool_thread(self):
        pool = self.enterContext(ThreadPoolExecutor(1))
        loop = asyncio.get_running_loop()

        def worker(slot):
            self.check(slot)
            return threading.get_native_id()

        async def tool(slot):
            self.check(slot)
            tid = await loop.run_in_executor(pool, worker, slot)
            await asyncio.create_task(asyncio.to_thread(self.check, slot))
            self.check(slot)
            return tid

        first, second = await asyncio.gather(
            self.run_a(tool, 1),
            self.carrier.run_tool(self.tasks["b"], "b", "epoch-b", tool, 2),
        )
        self.assertEqual(first, second)
        self.assertEqual(await loop.run_in_executor(pool, worker, 0), first)
        self.check(0)

    async def test_no_implicit_streams_or_deferred_results(self):
        def stream():
            yield self.fail()

        async def async_stream():
            yield self.fail()

        async def coroutine():
            self.fail()

        for function in (stream, async_stream, lambda: stream(), lambda: coroutine()):
            with self.assertRaisesRegex(AwError, "tid_carrier_unsupported_tool"):
                self.run_a(function)

        async def returns_stream():
            return stream()

        with self.assertRaisesRegex(AwError, "tid_carrier_unsupported_tool"):
            await self.run_a(returns_stream)
        self.check(0)

    def file_worker(self, run_tool=None):
        example = run_path(Path(__file__).parents[1] / "examples/tool_worker.py")
        return example["tool_worker"](run_tool or self.carrier.run_tool)

    async def test_file_worker_runs_with_the_dispatch_context(self):
        current = ContextVar("session")
        path = self.path.parent / "file"

        def append(slot, *, text):
            self.check(slot)
            self.assertEqual(current.get(), text)
            with path.open("a") as output:
                output.write(text)
            return threading.get_native_id()

        with self.file_worker() as run:
            current.set("a")
            first = run(self.tasks["a"], "a", "epoch-a", append, 1, text="a")
            current.set("b")
            tid = await first
            self.assertNotEqual(tid, threading.get_native_id())
            with self.assertRaises(FileNotFoundError):
                await run(
                    self.tasks["b"], "b", "epoch-b", path.with_name("missing").read_text
                )
            self.assertEqual(
                await run(self.tasks["b"], "b", "epoch-b", append, 2, text="b"), tid
            )
            self.assertEqual(path.read_text(), "ab")
            self.check(0)
            with self.assertRaisesRegex(AwError, "tid_carrier_binding_mismatch"):
                await run(self.tasks["b"], "b", "epoch-a", self.fail)

    async def test_file_worker_reuses_thread_after_policy_denial(self):
        def denied():
            self.check(1)
            raise PermissionError(errno.EPERM, "denied")

        with self.file_worker() as run:
            with self.assertRaisesRegex(AwError, "tid_carrier_policy_denied"):
                await run(self.tasks["a"], "a", "epoch-a", denied)
            await run(self.tasks["b"], "b", "epoch-b", self.check, 2)

    async def test_file_worker_drains_before_delivering_cancellation(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        finished = threading.Event()

        def work():
            loop.call_soon_threadsafe(started.set)
            self.assertTrue(release.wait(5))
            self.check(1)
            finished.set()

        with self.file_worker() as run:
            active = asyncio.create_task(run(self.tasks["a"], "a", "epoch-a", work))
            try:
                await asyncio.wait_for(started.wait(), 5)
                queued = asyncio.create_task(
                    run(self.tasks["b"], "b", "epoch-b", self.fail)
                )
                await asyncio.sleep(0)
                queued.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await queued
                for _ in range(2):
                    active.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(active.done())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await active
            self.assertTrue(finished.is_set())
            await run(self.tasks["b"], "b", "epoch-b", self.check, 2)

    async def test_file_worker_retires_on_restore_failure(self):
        from concurrent.futures import CancelledError

        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def broken(task, session, epoch, call):
            self.carrier.run_tool(task, session, epoch, call)
            loop.call_soon_threadsafe(started.set)
            self.assertTrue(release.wait(5))
            raise OSError("restore failed")

        with self.file_worker(broken) as run:
            first = asyncio.create_task(
                run(self.tasks["a"], "a", "epoch-a", self.check, 1)
            )
            try:
                await asyncio.wait_for(started.wait(), 5)
                queued = asyncio.create_task(
                    run(self.tasks["b"], "b", "epoch-b", self.fail)
                )
                await asyncio.sleep(0)
            finally:
                release.set()
            with self.assertRaisesRegex(OSError, "restore failed"):
                await first
            with self.assertRaises(CancelledError):
                await queued
            with self.assertRaises(RuntimeError):
                await run(self.tasks["b"], "b", "epoch-b", self.fail)

    async def test_file_worker_rejects_deferred_work(self):
        async def later():
            self.fail()

        class Lines:
            async def __aiter__(self):
                yield self.fail()

        for operation in (later, Lines):
            with self.file_worker() as run:
                with self.assertRaisesRegex(AwError, "tid_carrier_unsupported_tool"):
                    await run(self.tasks["a"], "a", "epoch-a", operation)
