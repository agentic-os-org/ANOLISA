"""Check the identity at native operations after profile admission."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import nullcontext
from contextvars import copy_context
from unittest.mock import AsyncMock

from aw_sdk import AwError
from aw_sdk._execution_context import tool_execution
from aw_sdk._profile_process import ProcessProfile
from aw_sdk.profile_source import function_code_sha256
from aw_sdk.sources import ExecutionContext, SourceDenied, current_execution_context
from test_profile_eval import capability, document, field, target
from test_profile_source import BLOCK, CONTINUE, MODULE, ProfileFixture, tool_target
from tid_carrier_fixture import CarrierCase


class ProfileExecutionTests(ProfileFixture):
    async def test_concurrent_tools_publish_only_the_admitted_identity(self) -> None:
        entered, resume = asyncio.Event(), asyncio.Event()
        host = {"session": "a", "call": "one"}
        seen, copies = [], []
        failure = LookupError("native failure")

        def operation() -> None:
            seen.append(current_execution_context())
            copies.append(copy_context())

        async def run(payload: dict, metadata: dict) -> str:
            if payload["command"] == "hold":
                entered.set()
                await resume.wait()
            operation()
            if payload["command"] == "fail":
                raise failure
            return payload["command"]

        async def handler(event: str, payload: dict) -> dict:
            self.assertIsNone(current_execution_context())
            await asyncio.sleep(0)
            command = payload["input"]["command"]
            if command == "deny":
                return BLOCK
            if command in host:
                host[command] = "changed"
            return CONTINUE

        self.module.run = run
        spec = tool_target(code_sha256=function_code_sha256(run))
        spec["fields"].update(
            session_id=field("arg.1.session"), call_id=field("arg.1.call")
        )
        profile = await self.activate([spec], handler, origin="custom")

        async def request(command: str, metadata: dict) -> str:
            async with profile.request():
                return await self.module.run({"command": command}, metadata)

        first = asyncio.create_task(request("hold", host))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            other = {"session": "b", "call": "two"}
            self.assertEqual(await request("ok", other), "ok")
            self.assertIsNone(current_execution_context())
        finally:
            resume.set()
            self.assertEqual(await first, "hold")
        self.assertEqual(
            seen,
            [
                ExecutionContext("task-1", "b", "two", "run"),
                ExecutionContext("task-0", "a", "one", "run"),
            ],
        )
        with self.assertRaises(SourceDenied):
            await request("deny", host)
        for name in ("session", "call"):
            with self.assertRaisesRegex(AwError, "source_input_mutated"):
                await request(name, host)
        self.assertEqual(len(seen), 2)
        with self.assertRaises(LookupError) as caught:
            await request("fail", other)
        self.assertIs(caught.exception, failure)
        self.assertIsNone(current_execution_context())
        for copy in copies:
            self.assertIsNone(copy.run(current_execution_context))

    async def test_identity_cannot_change_before_the_first_hook(self) -> None:
        seen = []

        def operation() -> None:
            seen.append(current_execution_context())

        async def run(payload: dict, host: dict) -> None:
            operation()

        async def chunks(payload: dict, host: dict) -> AsyncIterator[None]:
            yield operation()

        def items(payload: dict, host: dict) -> Iterator[None]:
            yield operation()

        specs = []
        for fn, shape in ((run, "async"), (chunks, "async_iter"), (items, "sync_iter")):
            setattr(self.module, fn.__name__, fn)
            spec = tool_target(fn.__name__, call=shape)
            del spec["hooks"]["tool.after"], spec["fields"]["result"]
            spec["fields"].update(
                session_id=field("arg.1.session"),
                call_id=field("arg.1.call"),
                tool_name=field("arg.1.name"),
            )
            specs.append(spec)

        profile = ProcessProfile.probe(document(*specs))
        profile.cooperative = True
        self.addAsyncCleanup(profile.teardown)
        profile.install()
        profile.verify()
        handler = AsyncMock(return_value=CONTINUE)
        language = self.fake_language(profile, handler, None)
        open_task = language.instance.task
        entered, resume = asyncio.Event(), asyncio.Event()

        async def wait_for_scope(**options):
            entered.set()
            await resume.wait()
            return await open_task(**options)

        language.instance.task = wait_for_scope
        await profile.activate(language)
        for name, first in (
            ("run", lambda value: value),
            ("chunks", anext),
            ("items", lambda value: asyncio.to_thread(next, value)),
        ):
            tool = getattr(self.module, name)
            original = {"session": "a", "call": "one", "name": "run"}
            for key in original:
                with self.subTest(name=name, key=key, phase="scope"):
                    entered.clear()
                    resume.clear()
                    host = original.copy()
                    pending = asyncio.ensure_future(first(tool({}, host)))
                    await asyncio.wait_for(entered.wait(), 2)
                    host[key] = "changed"
                    resume.set()
                    with self.assertRaisesRegex(AwError, "source_input_mutated"):
                        await pending

            for request in (profile.request, nullcontext):
                for key in original:
                    with self.subTest(name=name, key=key, request=request.__name__):
                        async with request():
                            host = original.copy()
                            pending = tool({}, host)
                            host[key] = "changed"
                            with self.assertRaisesRegex(
                                AwError, "source_input_mutated"
                            ):
                                await first(pending)
                handler.assert_not_awaited()
                self.assertEqual(seen, [])

                async with request():
                    pending = tool({}, original)
                    await first(pending)
                    if name == "chunks":
                        await pending.aclose()
                    elif name == "items":
                        await asyncio.to_thread(pending.close)
                    task = self.tasks[-1]
                    [(event, payload)] = task.events
                    self.assertEqual(event, "tool.before")
                    self.assertEqual(payload["session_id"], "a")
                    self.assertEqual(payload["call_id"], "one")
                    self.assertEqual(payload["name"], "run")
                    expected = ExecutionContext(
                        task.binding["instance_id"], "a", "one", "run"
                    )
                    self.assertEqual(seen, [expected])
                    handler.assert_awaited_once()
                    handler.reset_mock()
                    seen.clear()

    async def test_lazy_identity_errors_wait_for_admission(self) -> None:
        async def run(payload: dict, host: dict) -> str:
            self.assertIsNone(current_execution_context())
            return "native"

        self.module.run = run
        spec = tool_target()
        spec["fields"]["tool_name"] = field("arg.1.name")
        profile = await self.activate(
            [spec], AsyncMock(return_value=CONTINUE), availability="native_fallback"
        )
        async with profile.request() as session:
            for host, code in (
                ({}, "source_profile_field_missing"),
                ({"name": 1}, "source_profile_text_required"),
                ({"name": ""}, "source_invalid_identity"),
            ):
                pending = self.module.run({}, host)
                with self.assertRaises(AwError) as caught:
                    await pending
                self.assertEqual(caught.exception.code, code)
            pending = self.module.run({}, {"name": 1})
            session.task.fallback = True
            self.assertEqual(await pending, "native")
            self.assertEqual(await self.module.run({}, {}), "native")
            self.assertEqual(session.task.events, [])

    async def test_lazy_turn_rejects_drift_before_session_start(self) -> None:
        async def run(prompt: str, host: dict) -> None:
            self.fail("changed turn reached native execution")

        self.module.run = run
        spec = target(
            MODULE,
            call="async",
            hooks={
                e: capability() for e in ("session.start", "input.submit", "turn.stop")
            },
            fields={
                "prompt": field("arg.0"),
                "session_id": field("arg.1.session"),
                "turn_id": field("arg.1.turn"),
            },
        )
        profile = ProcessProfile.probe(document(spec))
        profile.cooperative = True
        self.addAsyncCleanup(profile.teardown)
        profile.install()
        profile.verify()
        await profile.activate(
            self.fake_language(profile, AsyncMock(return_value=CONTINUE), None)
        )
        for request in (profile.request, nullcontext):
            for change in ("session", "turn"):
                with self.subTest(change=change, request=request.__name__):
                    async with request():
                        host = {"session": "a", "turn": "first"}
                        pending = self.module.run("hello", host)
                        host[change] = "late"
                        with self.assertRaises(AwError) as caught:
                            await pending
                        self.assertEqual(caught.exception.code, "source_input_mutated")
                        self.assertEqual(self.tasks[-1].events, [])

    async def test_draining_stream_keeps_nested_tool_entry_identity(self) -> None:
        async def nested(payload: dict, host: dict) -> str:
            self.fail("changed tool reached native execution")

        async def stream(payload: dict) -> AsyncIterator[str]:
            yield "first"
            host = {"session": "a", "call": "one"}
            pending = self.module.nested({}, host)
            host.update(session="b", call="two")
            yield await pending

        self.module.stream, self.module.nested = stream, nested
        outer = tool_target("stream", call="async_iter")
        inner = tool_target("nested")
        inner["fields"].update(
            session_id=field("arg.1.session"), call_id=field("arg.1.call")
        )
        for spec in (outer, inner):
            del spec["hooks"]["tool.after"], spec["fields"]["result"]
        handler = AsyncMock(return_value=CONTINUE)
        profile = await self.activate([outer, inner], handler)
        async with profile.request():
            it = self.module.stream({})
            self.assertEqual(await anext(it), "first")
            drain = asyncio.create_task(profile.teardown())
            await asyncio.sleep(0)
            self.assertEqual(profile._state, "draining")
            with self.assertRaisesRegex(AwError, "source_input_mutated"):
                await anext(it)
            await it.aclose()
        await asyncio.wait_for(drain, 2)
        handler.assert_awaited_once()

    async def test_implicit_fallback_skips_identity_validation(self) -> None:
        async def run(payload: dict, host: dict) -> int:
            self.assertIsNone(current_execution_context())
            return host["call"]

        self.module.run = run
        spec = tool_target()
        spec["fields"]["call_id"] = field("arg.1.call")
        profile = ProcessProfile.probe(document(spec), availability="native_fallback")
        profile.cooperative = True
        self.addAsyncCleanup(profile.teardown)
        profile.install()
        profile.verify()
        handler = AsyncMock(return_value=CONTINUE)
        language = self.fake_language(profile, handler, None)
        open_task = language.instance.task

        async def fallback(**options):
            task = await open_task(**options)
            task.fallback = True
            return task

        language.instance.task = fallback
        await profile.activate(language)
        self.assertEqual(await self.module.run({}, {"call": 1}), 1)
        handler.assert_not_awaited()

    async def test_call_id_is_fixed_before_session_start(self) -> None:
        metadata = {"call": "one"}

        async def handler(event: str, payload: dict) -> dict:
            self.assertEqual(event, "session.start")
            metadata["call"] = "two"
            return CONTINUE

        async def run(payload: dict, host: dict) -> None:
            self.fail("changed call reached native execution")

        self.module.run = run
        spec = tool_target()
        spec["hooks"]["session.start"] = capability()
        spec["fields"]["call_id"] = field("arg.1.call")
        profile = await self.activate([spec], handler)
        async with profile.request():
            with self.assertRaisesRegex(AwError, "source_input_mutated"):
                await self.module.run({}, metadata)
        self.assertEqual(len(self.tasks[0].events), 1)

    async def test_nested_fallback_masks_only_the_inner_tool(self) -> None:
        def sync(payload: dict) -> None:
            self.assertIsNone(current_execution_context())

        async def inner(payload: dict) -> None:
            await asyncio.sleep(0)
            sync(payload)

        def items(payload: dict) -> Iterator[str]:
            try:
                sync(payload)
                yield "sync"
            finally:
                sync(payload)

        async def chunks(payload: dict) -> AsyncIterator[str]:
            try:
                await inner(payload)
                yield "async"
            finally:
                await inner(payload)

        async def check_cached() -> None:
            parent = current_execution_context()
            self.assertIsNotNone(parent)
            await cached_inner({})
            await asyncio.to_thread(cached_sync, {})
            stream = cached_items({})
            self.assertEqual(await asyncio.to_thread(next, stream), "sync")
            await asyncio.to_thread(stream.close)
            result = cached_chunks({})
            self.assertEqual(await anext(result), "async")
            self.assertIs(current_execution_context(), parent)
            await result.aclose()
            self.assertIs(current_execution_context(), parent)

        drain: asyncio.Task[None]

        async def run(payload: dict) -> str:
            nonlocal drain
            async with profile.request() as sub:
                sub.task.fallback = True
                await check_cached()
            drain = asyncio.create_task(profile.teardown())
            await asyncio.sleep(0)
            self.assertEqual(profile._state, "draining")
            await check_cached()
            return "done"

        self.module.run, self.module.inner, self.module.sync = run, inner, sync
        self.module.items, self.module.chunks = items, chunks
        specs = [
            tool_target(),
            tool_target("inner"),
            tool_target("sync", call="sync"),
            tool_target("items", call="sync_iter"),
            tool_target("chunks", call="async_iter"),
        ]
        for spec in specs:
            del spec["hooks"]["tool.after"], spec["fields"]["result"]
        profile = await self.activate(
            specs, AsyncMock(return_value=CONTINUE), availability="native_fallback"
        )
        cached_inner, cached_sync = self.module.inner, self.module.sync
        cached_items, cached_chunks = self.module.items, self.module.chunks
        async with profile.request():
            self.assertEqual(await self.module.run({}), "done")
        self.assertEqual(self.tasks[1].events, [])
        await asyncio.wait_for(drain, 2)
        native = cached_items({})
        self.assertIs(native.gi_code, items.__code__)
        native.close()
        with tool_execution("another-task", "other", "outer", "parent"):
            await check_cached()

    async def test_stream_reads_and_close_restore_the_consumer(self) -> None:
        closed = []

        def sync(payload: dict) -> Iterator[str]:
            try:
                yield current_execution_context().call_id
            finally:
                closed.append(current_execution_context().call_id)

        async def stream(payload: dict) -> AsyncIterator[str]:
            try:
                await asyncio.sleep(0)
                yield current_execution_context().call_id
            finally:
                closed.append(current_execution_context().call_id)

        self.module.sync, self.module.stream = sync, stream
        specs = [
            tool_target("sync", call="sync_iter"),
            tool_target("stream", call="async_iter"),
        ]
        for spec in specs:
            del spec["hooks"]["tool.after"], spec["fields"]["result"]
        profile = await self.activate(specs, AsyncMock(return_value=CONTINUE))
        async with profile.request():
            items = self.module.sync({})
            self.assertEqual(
                await asyncio.to_thread(next, items),
                self.tasks[0].events[0][1]["call_id"],
            )
            await asyncio.to_thread(items.close)
            chunks = self.module.stream({})
            self.assertEqual(await anext(chunks), self.tasks[0].events[1][1]["call_id"])
            self.assertIsNone(current_execution_context())
            await chunks.aclose()
        self.assertEqual(closed, [p["call_id"] for _, p in self.tasks[0].events])
        self.assertIsNone(current_execution_context())


class ProfileCarrierTests(ProfileFixture, CarrierCase):
    def setUp(self) -> None:
        ProfileFixture.setUp(self)
        CarrierCase.setUp(self)

    async def test_sync_operation_selects_a_host_carrier_slot(self) -> None:
        check = self.carrier.wrap(self.check)

        def operation() -> int:
            identity = current_execution_context()
            with self.carrier.request(identity.session_id):
                return check(2)

        def run(payload: dict, session: str) -> int:
            try:
                return operation()
            finally:
                self.check(0)

        self.module.run = run
        spec = tool_target(call="sync")
        spec["fields"]["session_id"] = field("arg.1")
        profile = await self.activate([spec], AsyncMock(return_value=CONTINUE))
        async with profile.request():
            self.assertEqual(await asyncio.to_thread(self.module.run, {}, "b"), 2)
