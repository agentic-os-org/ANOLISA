"""Inspect the calling thread's Linux table through independent reads."""

import asyncio
import inspect
import json
import os
import struct
import tempfile
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any, get_type_hints
from unittest.mock import Mock, patch

from aw_sdk import AwError, Instance
from aw_sdk.profile_source import ProfileSource
from aw_sdk.session_carrier import SessionCarrier
from aw_sdk.session_writer import SessionWriter
from aw_sdk.sources import LanguageSource, SourceDenied, current_execution_context
from aw_sdk.tid_carrier import TidCarrier
from test_profile_eval import document, field
from test_profile_source import ProfileFixture, tool_target
from tid_carrier_fixture import CarrierCase


class FrozenError(Exception):
    __slots__ = ()

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(name)


class ProfileThreadTests(ProfileFixture, CarrierCase):
    def setUp(self) -> None:
        ProfileFixture.setUp(self)
        CarrierCase.setUp(self)
        self.table = self.enterContext(tempfile.TemporaryFile())
        self.table.truncate(1024 * 1024)
        self.writer = SessionWriter(self.table.fileno())
        self.addCleanup(self.writer.close)

    def marker(self, session: str | None, sequence: int) -> None:
        tid = threading.get_native_id()
        row = os.pread(self.table.fileno(), 1024, tid % 1024 * 1024)
        owner, version, *values = struct.unpack("=QQ256s512s240s", row)
        self.assertEqual(version, sequence)
        self.assertEqual(owner, (os.getpid() << 32) | tid if session else 0)
        self.assertEqual(
            [v.rstrip(b"\0").decode() for v in values],
            ["parent", session, "epoch-" + session] if session else ["", "", ""],
        )

    async def install(
        self,
        carrier: SessionCarrier | TidCarrier,
        epoch: str | Callable[[str], str],
        **shapes: str,
    ) -> ProfileSource:
        specs = []
        for name, shape in shapes.items():
            spec = tool_target(name, call=shape)
            del spec["hooks"]["tool.after"], spec["fields"]["result"]
            spec["fields"]["session_id"] = field("arg.1")
            specs.append(spec)
        source = ProfileSource.probe(
            document(*specs),
            thread_carrier=carrier,
            session_epoch=epoch,
            availability="native_fallback",
        )
        routes = {
            "hooks": [
                {
                    "event": "tool.before",
                    "step": "gate",
                    "on_error": "block",
                    "budget_ms": 1000,
                }
            ]
        }

        async def rpc(endpoint: str, identity: dict, op: dict, timeout: int) -> dict:
            if op["method"] == "sdk_callback":
                denied = op["native_input"]["input"].get("command") == "blocked"
                return {
                    "result": {"code": 2 if denied else 0, "stdout": [], "stderr": []}
                }
            return {
                "result": {
                    "open_scope": {"instance_id": "child"},
                    "scope_policy": routes,
                }.get(op["method"], {})
            }

        self.enterContext(patch("aw_sdk.client.rpc", side_effect=rpc))
        self.addAsyncCleanup(source.teardown)
        source.install()
        source.verify()
        instance = Instance(
            endpoint="unused",
            target="app",
            capabilities=source.capabilities,
            availability=source.availability,
            install=lambda _: True,
        )
        instance.state = "ready"
        instance.connection = {
            "routes": routes,
            "identity": {},
            "handle": {"binding": {"instance_id": "parent"}},
        }
        language = LanguageSource(instance)
        with patch.object(language, "connect", return_value=True):
            await source.activate(language)
        return source

    async def test_nested_sync_calls_restore_the_parent_on_success_and_error(
        self,
    ) -> None:
        failure = LookupError("native")

        def run(payload: dict, session: str) -> str:
            self.assertEqual(current_execution_context().task_id, "child")
            self.marker(session, payload["version"])
            if session == "b":
                raise failure
            with self.assertRaises(LookupError) as caught:
                self.module.run({"version": 4}, "b")
            self.assertIs(caught.exception, failure)
            self.marker("a", 6)
            return "ok"

        self.module.run = run
        profile = await self.install(
            SessionCarrier(self.writer), lambda s: "epoch-" + s, run="sync"
        )

        def exercise() -> None:
            self.assertEqual(self.module.run({"version": 2}, "a"), "ok")
            self.marker(None, 8)
            with self.assertRaises(LookupError):
                self.module.run({"version": 10}, "b")
            self.marker(None, 12)

        async with profile.request():
            await asyncio.to_thread(exercise)

    async def test_slot_registry_checks_parent_and_epoch(self) -> None:
        data = json.loads(self.registry.read_text())
        for row in data["sessions"].values():
            row.update(
                cwd=os.getcwd(),
                adapter="sdk",
                binding_id="app",
                instance_id="parent",
                session_epoch="first",
            )
        self.registry.write_text(json.dumps(data))

        def run(payload: dict, session: str) -> int:
            if session == "b":
                self.check(2)
                raise LookupError("native")
            self.check(1)
            with self.assertRaises(LookupError):
                self.module.run({}, "b")
            return self.check(1)

        self.module.run = run
        profile = await self.install(self.carrier, "first", run="sync")

        def exercise() -> None:
            self.assertEqual(self.module.run({}, "a"), 1)
            self.check(0)
            data["sessions"]["a"]["session_epoch"] = "second"
            self.registry.write_text(json.dumps(data))
            with self.assertRaisesRegex(AwError, "binding_mismatch"):
                self.module.run({}, "a")
            self.check(0)

        async with profile.request():
            await asyncio.to_thread(exercise)

    async def test_block_fallback_and_deferred_results(self) -> None:
        operation = Mock()

        def run(payload: dict, session: str) -> Any:
            return operation()

        self.module.run = run
        epoch = Mock(return_value="epoch-a")
        profile = await self.install(SessionCarrier(self.writer), epoch, run="sync")

        def exercise() -> None:
            with self.assertRaises(SourceDenied):
                self.module.run({"command": "blocked"}, "a")
            self.marker(None, 0)
            operation.assert_not_called()
            epoch.assert_not_called()
            for index, result in enumerate((iter([1]), asyncio.sleep(0)), 1):
                operation.return_value = result
                with self.assertRaisesRegex(
                    AwError, "source_target_call_shape_mismatch"
                ) as caught:
                    self.module.run({}, "a")
                self.assertTrue(caught.exception.tool_executed)
                self.marker(None, index * 4)

        async with profile.request() as session:
            await asyncio.to_thread(exercise)
            session.task.fallback = True
            operation.return_value = "native"
            self.assertEqual(
                await asyncio.to_thread(self.module.run, {}, "a"), "native"
            )
            self.assertEqual(epoch.call_count, 2)

    async def test_restore_failure_records_execution_and_stops_reuse(self) -> None:
        calls = Mock(return_value="done")

        def run(payload: dict, session: str) -> str:
            return calls()

        self.module.run = run
        carrier = SessionCarrier(lambda marker: marker is not None)
        profile = await self.install(carrier, "first", run="sync")
        async with profile.request():
            with self.assertRaisesRegex(AwError, "publication_failed") as caught:
                await asyncio.to_thread(self.module.run, {}, "a")
            self.assertTrue(caught.exception.tool_executed)
            with self.assertRaisesRegex(AwError, "publication_failed"):
                await asyncio.to_thread(self.module.run, {}, "a")
        calls.assert_called_once()

    async def assert_restore_failure(self) -> AwError:
        with self.assertRaisesRegex(
            AwError, "tid_carrier_publication_failed"
        ) as caught:
            await asyncio.to_thread(self.module.run, {}, "a")
        self.assertIs(caught.exception.tool_executed, True)
        return caught.exception

    async def test_restore_failure_drains_returned_task_before_release(self) -> None:
        loop = asyncio.get_running_loop()
        release = asyncio.Event()
        drained = asyncio.Event()
        side_effects = []
        tasks = []

        async def work() -> None:
            try:
                await release.wait()
                side_effects.append("ran")
            finally:
                await asyncio.sleep(0)
                drained.set()

        async def start() -> asyncio.Task:
            task = asyncio.create_task(work())
            tasks.append(task)
            await asyncio.sleep(0)
            return task

        def run(payload: dict, session: str) -> asyncio.Task:
            return asyncio.run_coroutine_threadsafe(start(), loop).result(2)

        self.module.run = run
        carrier = SessionCarrier(lambda marker: marker is not None)
        profile = await self.install(carrier, "first", run="sync")
        async with profile.request():
            await self.assert_restore_failure()
            cancelled = tasks[0].cancelled()
            finished = drained.is_set()
        await profile.teardown()
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual(side_effects, [])
        self.assertTrue(cancelled)
        self.assertTrue(finished)

    async def test_restore_failure_retains_admission_for_foreign_task(self) -> None:
        foreign = asyncio.new_event_loop()
        self.addCleanup(foreign.close)
        rejected = asyncio.Event()
        closed_at_cleanup = []

        async def work() -> None:
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                closed_at_cleanup.append(session.closed)

        async def serve() -> None:
            nonlocal session
            async with profile.request() as session:
                await self.assert_restore_failure()
                rejected.set()

        session = None
        worker = foreign.create_task(work())
        await asyncio.to_thread(foreign.run_until_complete, asyncio.sleep(0))
        self.module.run = lambda payload, session: worker
        profile = await self.install(
            SessionCarrier(lambda marker: marker is not None), "first", run="sync"
        )
        owner = asyncio.create_task(serve())
        try:
            await asyncio.wait_for(rejected.wait(), 2)
            stopping = asyncio.create_task(profile.teardown())
            await asyncio.sleep(0)
            self.assertFalse(stopping.done())
            await asyncio.to_thread(
                foreign.run_until_complete, asyncio.wait((worker,), timeout=1)
            )
            await asyncio.wait_for(asyncio.gather(owner, stopping), 2)
            self.assertTrue(worker.cancelled())
            self.assertEqual(closed_at_cleanup, [False])
        finally:
            if not worker.done():
                worker.cancel()
                await asyncio.to_thread(
                    foreign.run_until_complete,
                    asyncio.gather(worker, return_exceptions=True),
                )

    async def test_restore_failure_keeps_closed_loop_cleanup_error(self) -> None:
        foreign = asyncio.new_event_loop()
        pending = foreign.create_future()
        foreign.close()
        self.module.run = lambda payload, session: pending
        profile = await self.install(
            SessionCarrier(lambda marker: marker is not None), "first", run="sync"
        )
        async with profile.request():
            failure = await self.assert_restore_failure()
            self.assertIsInstance(failure.__cause__, AwError)
            self.assertEqual(failure.__cause__.code, "source_cleanup_unconfirmed")

    async def test_restore_failure_closes_deferred_results(self) -> None:
        closed = []

        def items() -> Iterator[int]:
            try:
                yield 1
            finally:
                closed.append("sync")
                raise ValueError("close failed")

        async def stream() -> AsyncIterator[int]:
            try:
                yield 1
            finally:
                await asyncio.sleep(0)
                closed.append("async")

        sync = items()
        chunks = stream()
        next(sync)
        await anext(chunks)
        for value in (
            sync,
            chunks,
            asyncio.sleep(0),
            asyncio.get_running_loop().create_future(),
        ):
            with self.subTest(kind=type(value)):
                self.module.run = lambda payload, session, result=value: result
                failure = AwError("tid_carrier_publication_failed")
                carrier = SessionCarrier(Mock(side_effect=[True, failure]))
                profile = await self.install(carrier, "first", run="sync")
                async with profile.request():
                    self.assertIs(await self.assert_restore_failure(), failure)
                    if value is sync:
                        self.assertIsInstance(failure.__cause__, ValueError)
                        self.assertEqual(closed, ["sync"])
                    if value is chunks:
                        self.assertEqual(closed, ["sync", "async"])
                await profile.teardown()
                if asyncio.isfuture(value):
                    self.assertTrue(value.cancelled())
                elif inspect.iscoroutine(value):
                    self.assertIsNone(value.cr_frame)

    async def test_successful_restore_preserves_native_exceptions(self) -> None:
        def run(payload: dict, session: str) -> None:
            raise failure

        self.module.run = run
        publish = Mock(return_value=True)
        profile = await self.install(SessionCarrier(publish), "first", run="sync")
        async with profile.request():
            for failure in (LookupError("native"), FrozenError("frozen native")):
                with self.subTest(error=type(failure)):
                    publish.reset_mock()
                    with self.assertRaises(type(failure)) as caught:
                        await asyncio.to_thread(self.module.run, {}, "a")
                    self.assertIs(caught.exception, failure)
                    self.assertFalse(hasattr(failure, "tool_executed"))
                    self.assertEqual(publish.call_count, 2)
                    publish.assert_called_with(None)

    async def test_restore_failure_keeps_both_exception_chains(self) -> None:
        def run(payload: dict, session: str) -> None:
            raise failure

        for failure in (LookupError("native"), FrozenError("frozen native")):
            for restore in (FrozenError("restore"), RuntimeError("restore")):
                with self.subTest(native=type(failure), restore=type(restore)):
                    frozen = isinstance(restore, FrozenError)
                    if not frozen:
                        inner = ValueError("inner")
                        restore.__cause__ = inner
                    self.module.run = run
                    publish = Mock(side_effect=[True, restore])
                    profile = await self.install(
                        SessionCarrier(publish), "first", run="sync"
                    )
                    async with profile.request():
                        with self.assertRaises(
                            AwError if frozen else RuntimeError
                        ) as caught:
                            await asyncio.to_thread(self.module.run, {}, "a")
                    await profile.teardown()
                    error = caught.exception
                    self.assertIs(error.tool_executed, True)
                    if frozen:
                        self.assertEqual(error.code, "source_result_processing_failed")
                        self.assertIs(error.__cause__, restore)
                        self.assertIs(restore.__cause__, failure)
                    else:
                        self.assertIs(error, restore)
                        self.assertIs(restore.__cause__, inner)
                        self.assertIs(inner.__cause__, failure)

    async def test_restore_failure_preserves_native_error(self) -> None:
        failure = LookupError("native")

        def run(payload: dict, session: str) -> None:
            raise failure

        self.module.run = run
        publish = Mock(side_effect=[True, False])
        profile = await self.install(SessionCarrier(publish), "first", run="sync")
        async with profile.request():
            with self.assertRaisesRegex(
                AwError, "tid_carrier_publication_failed"
            ) as caught:
                await asyncio.to_thread(self.module.run, {}, "a")
        self.assertEqual(publish.call_count, 2)
        self.assertIs(caught.exception.tool_executed, True)
        self.assertIs(caught.exception.__cause__, failure)

    async def test_async_and_iterators_never_publish(self) -> None:
        async def run(payload: dict, session: str) -> None:
            await asyncio.sleep(0)
            self.marker(None, 0)

        async def stream(payload: dict, session: str) -> AsyncIterator[int]:
            await run(payload, session)
            yield 1

        def items(payload: dict, session: str) -> Iterator[int]:
            self.marker(None, 0)
            yield 2

        self.module.run, self.module.stream, self.module.items = run, stream, items
        epoch = Mock(side_effect=AssertionError("unexpected epoch lookup"))
        profile = await self.install(
            SessionCarrier(self.writer),
            epoch,
            run="async",
            stream="async_iter",
            items="sync_iter",
        )
        async with profile.request():
            await self.module.run({}, "a")
            self.assertEqual([i async for i in self.module.stream({}, "a")], [1])
            self.assertEqual(
                await asyncio.to_thread(list, self.module.items({}, "a")), [2]
            )
        epoch.assert_not_called()

    def test_carrier_type_hints_resolve_at_runtime(self) -> None:
        for method in (ProfileSource.__init__, ProfileSource.probe):
            with self.subTest(method=method):
                hints = get_type_hints(method)
                self.assertIn("thread_carrier", hints)
                self.assertIn("session_epoch", hints)

    def test_probe_requires_a_carrier_and_epoch_together(self) -> None:
        for carrier, epoch in (
            (None, "first"),
            (object(), "first"),
            (self.carrier, " "),
        ):
            with self.assertRaisesRegex(AwError, "source_profile_invalid"):
                ProfileSource.probe(
                    document(tool_target()), thread_carrier=carrier, session_epoch=epoch
                )
