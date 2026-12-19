"""Inspect the calling thread's Linux table through independent reads."""

import asyncio
import json
import os
import struct
import tempfile
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any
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
        instance.state = "ready"
        instance.connection = {
            "routes": routes,
            "identity": {},
            "handle": {"binding": {"instance_id": "parent"}},
        }
        language = LanguageSource(instance)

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
