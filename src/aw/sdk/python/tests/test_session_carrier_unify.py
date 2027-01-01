"""Check opt-in v3 publication on the thread that performs each operation."""

import asyncio
import gc
import hashlib
import mmap
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import weakref
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from aw_sdk import AwError, Instance, Task
from aw_sdk._tid_map import map_region
from aw_sdk.sight_session_writer import SightSessionCarrier, SightSessionWriter
from aw_sdk.sources import LanguageSource
from service_fixture import mutation_service
from source_fixture import read_provider_log


class DeploymentTests(unittest.TestCase):
    def test_disabled_deployment_skips_native_imports(self) -> None:
        subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "import sys; from aw_sdk.deployment import open_optional_session_carrier; "
                "assert open_optional_session_carrier() is None; "
                "assert not {'aw_sdk._tid_map', 'aw_sdk.sight_session_writer'} & sys.modules.keys()",
            ],
            env=dict(os.environ, AW_SIGHT_CARRIER_ENABLED="0"),
            check=True,
            timeout=5,
        )

    def test_no_discovery_without_opt_in(self) -> None:
        with (
            patch.dict(os.environ, {"AW_SIGHT_CARRIER_SOCKET": "relative"}, clear=True),
            patch.object(socket, "socket", side_effect=AssertionError),
            patch.object(os, "open", side_effect=AssertionError),
            patch.object(os, "dup", side_effect=AssertionError),
        ):
            self.assertIsNone(SightSessionWriter.from_deployment())
            self.assertIsNone(
                SightSessionCarrier.from_deployment(aw_instance_id="root")
            )
            self.assertIsNone(SightSessionCarrier.from_deployment(enabled=False, fd=3))
            os.environ["AW_SIGHT_CARRIER_ENABLED"] = "1"
            self.assertIsNone(SightSessionWriter.from_deployment(enabled=False))

    def test_bad_settings_fail_before_connect_or_dup(self) -> None:
        options = dict(peer_uid=0, aw_instance_id="root")
        with (
            patch.dict(os.environ, clear=True),
            patch.object(socket, "socket", side_effect=AssertionError),
            patch.object(os, "dup", side_effect=AssertionError),
        ):
            for extra in (
                {"socket_path": "relative"},
                {"peer_uid": True},
                {"peer_uid": -1},
                {"peer_uid": 0xFFFFFFFF},
                {"aw_instance_id": " "},
                {"aw_instance_id": "x\n"},
                {"registration_id": ""},
                {"instance_key": str(uuid4()) + "\n"},
                {"fd": 3},
            ):
                with self.subTest(extra=extra), self.assertRaises(AwError):
                    SightSessionWriter.from_deployment(**(options | extra))
            for uid in ("", " 1", "+2", "1.5", "0xA", "4294967295"):
                os.environ["AW_SIGHT_CARRIER_PEER_UID"] = uid
                with self.assertRaises(AwError):
                    SightSessionWriter.from_deployment(
                        enabled=True, aw_instance_id="root"
                    )


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.file = self.enterContext(tempfile.TemporaryFile())
        self.file.truncate(65536)
        self.instance = Instance(
            endpoint="unused",
            target="app",
            capabilities={"adapter": "sdk"},
            availability="required",
            install=lambda _: True,
        )
        self.instance.connection = {"handle": {"binding": {"instance_id": "root"}}}
        self.instance.state = "ready"
        self.enterContext(patch.dict(os.environ))
        for name in tuple(os.environ):
            if name.startswith("AW_SIGHT_CARRIER_"):
                del os.environ[name]
        self.enterContext(
            patch("aw_sdk.sight_session_writer.platform.machine", return_value="x86_64")
        )
        self.a, self.b = self.task(), self.task()
        self.carrier = self.open_carrier(self.a)
        self.first = self.carrier.bind_session(self.a, "文é ")
        self.second = self.carrier.bind_session(self.b, "文e\u0301")

    def task(self) -> Task:
        task = Task(self.instance, self.instance.connection)
        task.binding = {"instance_id": str(uuid4())}
        task._acknowledged = True
        self.instance.tasks.add(task)
        return task

    def open_carrier(self, task: Task) -> SightSessionCarrier:
        registration, key = str(uuid4()), str(uuid4())
        status = dict(carrier_abi=3, registration_id=registration, instance_key=key)
        options = dict(
            fd=self.file.fileno(),
            handoff=[3, 1024, 64, status],
            registration_id=registration,
            instance_key=key,
            task=task,
        )
        with patch(
            "aw_sdk.sight_session_writer.map_region", side_effect=AssertionError
        ):
            for changes in (
                {"aw_instance_id": "other"},
                {"instance_key": str(uuid4())},
                {"registration_id": str(uuid4())},
            ):
                with self.assertRaisesRegex(AwError, "binding_mismatch"):
                    SightSessionCarrier.from_deployment(**(options | changes))

        def fixture(fd: int, stride: int, *, sender_verified: bool) -> mmap.mmap:
            self.assertTrue(sender_verified)
            return map_region(fd, stride)

        with patch("aw_sdk.sight_session_writer.map_region", side_effect=fixture):
            carrier = SightSessionCarrier.from_deployment(**options)
        assert carrier is not None
        self.addCleanup(carrier.close)
        return carrier

    def check(self, key: str | None = None) -> int:
        tid = threading.get_native_id()
        row = os.pread(self.file.fileno(), 64, (tid % 1024) * 64)
        version, owner, digest, role, active, reserved = struct.unpack("=QQ32sIIQ", row)
        self.assertEqual(version % 2, 0)
        if key is None:
            self.assertEqual(row[8:], bytes(56))
        else:
            self.assertEqual(owner, os.getpid() * 2**32 + tid)
            self.assertEqual((role, active, reserved), (1, 1, 0))
            self.assertEqual(
                digest,
                hashlib.sha256(
                    b"agentsight/session-carrier/v3\0" + key.encode()
                ).digest(),
            )
        return tid

    def test_closed_loops_are_released_on_registration(self) -> None:
        loops = []
        retained = asyncio.new_event_loop()
        original = retained.run_in_executor
        try:
            retained.run_until_complete(self.first.run(asyncio.sleep, 0))
        finally:
            retained.close()

        async def tool() -> None:
            loops.append(weakref.ref(asyncio.get_running_loop()))
            await asyncio.sleep(0)

        for _ in range(20):
            asyncio.run(self.first.run(tool))
            self.check()
        gc.collect()
        self.assertEqual(retained.run_in_executor, original)
        self.assertIsNone(retained.get_task_factory())
        self.assertTrue(all(ref() is None for ref in loops[:-1]))
        self.carrier.close()
        gc.collect()
        self.assertTrue(all(ref() is None for ref in loops))

    async def test_interleaving_pool_reuse_and_nested_failure(self) -> None:
        loop = asyncio.get_running_loop()
        pool = self.enterContext(ThreadPoolExecutor(1))
        barrier = asyncio.Barrier(2)

        def inner() -> None:
            self.check("文e\u0301")
            raise ValueError("tool")

        async def work(key: str) -> int:
            self.check(key)
            await barrier.wait()
            self.check(key)
            tid = await loop.run_in_executor(pool, self.check, key)
            await asyncio.to_thread(self.check, key)
            with self.assertRaisesRegex(ValueError, "tool"):
                self.second.run_sync(inner)
            self.check(key)
            return tid

        async with asyncio.timeout(5):
            a, b = await asyncio.gather(
                self.first.run(work, "文é "), self.second.run(work, "文e\u0301")
            )
        self.assertEqual(a, b)
        self.assertEqual(pool.submit(self.check).result(timeout=2), a)
        self.check()

    async def test_retired_session_cannot_publish_on_next_entry(self) -> None:
        started, resume = asyncio.Event(), asyncio.Event()
        callbacks = []

        async def suspended() -> None:
            callbacks.append(self.carrier.capture(self.fail))
            started.set()
            try:
                await resume.wait()
                self.fail("revoked operation resumed")
            finally:
                self.check()

        job = asyncio.create_task(self.first.run(suspended))
        await asyncio.wait_for(started.wait(), 2)
        self.check()
        self.first.close()
        before = os.pread(self.file.fileno(), 65536, 0)
        resume.set()
        with self.assertRaisesRegex(AwError, "unacknowledged"):
            await asyncio.wait_for(job, 2)
        for invoke in (callbacks[0], lambda: self.first.run_sync(self.fail)):
            with self.assertRaisesRegex(AwError, "unacknowledged"):
                invoke()
        self.assertEqual(before, os.pread(self.file.fileno(), 65536, 0))
        self.second.run_sync(self.check, "文e\u0301")
        self.check()

    async def test_cleanup_timeout_fences_new_and_suspended_bindings(self) -> None:
        started, resume, release = (asyncio.Event() for _ in range(3))
        cleaned = False

        async def suspended() -> None:
            nonlocal cleaned
            try:
                started.set()
                await resume.wait()
                self.fail("fenced tool resumed")
            finally:
                await asyncio.sleep(0)
                self.check()
                cleaned = True

        async def stream() -> AsyncIterator[int]:
            try:
                yield 1
            finally:
                await release.wait()

        job = asyncio.create_task(self.first.run(suspended))
        await asyncio.wait_for(started.wait(), 2)
        managed = self.carrier.manage_stream(stream())
        await anext(managed)
        before = os.pread(self.file.fileno(), 65536, 0)
        try:
            with patch("aw_sdk._tid_streams._CLEANUP_TIMEOUT", 0.05):
                with self.assertRaisesRegex(AwError, "cleanup_timeout"):
                    await asyncio.wait_for(managed.aclose(), 2)
            with (
                self.subTest("sync"),
                self.assertRaisesRegex(AwError, "cleanup_fenced"),
            ):
                self.second.run_sync(self.fail, "fenced tool ran")
            with (
                self.subTest("async"),
                self.assertRaisesRegex(AwError, "cleanup_fenced"),
            ):
                await self.second.run(asyncio.sleep, 0)
        finally:
            release.set()
            async with asyncio.timeout(2):
                while self.carrier._streams.jobs:
                    await asyncio.sleep(0)

        resume.set()
        with self.assertRaisesRegex(AwError, "cleanup_fenced"):
            await asyncio.wait_for(job, 2)
        self.assertTrue(cleaned)
        self.assertEqual(before, os.pread(self.file.fileno(), 65536, 0))

    async def test_task_loss_and_replacement_are_permanent(self) -> None:
        original = self.a.binding
        self.a.binding = dict(original)
        for replacement in (self.a.binding, original):
            self.a.binding = replacement
            with self.assertRaisesRegex(AwError, "unacknowledged"):
                await self.first.run(self.fail)
        closed = self.carrier.bind_session(self.a, "A")
        self.a.closed = True
        with self.assertRaisesRegex(AwError, "unacknowledged"):
            closed.run_sync(self.fail)
        self.assertEqual(os.pread(self.file.fileno(), 65536, 0), bytes(65536))
        self.second.run_sync(self.check, "文e\u0301")

    async def test_revocation_during_nested_sync_call_skips_restore(self) -> None:
        def outer() -> None:
            self.check("文é ")
            self.second.run_sync(self.first.close)
            self.check()

        self.first.run_sync(outer)
        self.check()
        self.second.run_sync(self.check, "文e\u0301")
        self.check()

        def direct() -> None:
            self.check("A")
            writer.run_tool_sync(self.b, "B", setattr, self.a, "closed", True)
            self.check()

        writer = self.carrier._writer
        assert writer is not None
        writer.run_tool_sync(self.a, "A", direct)
        self.check()
        writer.run_tool_sync(self.b, "B", self.check, "B")

    async def test_queued_work_rechecks_admission_on_pool_entry(self) -> None:
        pool = self.enterContext(ThreadPoolExecutor(1))
        release = threading.Event()
        pool.submit(release.wait, 3)
        loop = asyncio.get_running_loop()

        async def submit() -> list[asyncio.Future]:
            return [loop.run_in_executor(pool, self.fail)]

        (queued,) = await self.first.run(submit)
        self.first.close()
        before = os.pread(self.file.fileno(), 65536, 0)
        release.set()
        with self.assertRaisesRegex(AwError, "unacknowledged"):
            await asyncio.wait_for(queued, 3)
        self.assertEqual(before, os.pread(self.file.fileno(), 65536, 0))
        await loop.run_in_executor(pool, self.second.run_sync, self.check, "文e\u0301")
        await loop.run_in_executor(pool, self.check)

    async def test_child_revoked_before_first_step_closes_input(self) -> None:
        async def child() -> None:
            self.fail("stale child ran")

        coro = child()

        async def launch() -> list[asyncio.Task]:
            task = asyncio.create_task(coro)
            self.first.close()
            return [task]

        (task,) = await self.first.run(launch)
        before = os.pread(self.file.fileno(), 65536, 0)
        with self.assertRaisesRegex(AwError, "unacknowledged"):
            await asyncio.wait_for(task, 2)
        self.assertIsNone(coro.cr_frame)
        self.assertEqual(before, os.pread(self.file.fileno(), 65536, 0))

    async def test_native_cancellation_clears_and_restores(self) -> None:
        entered = asyncio.Event()

        async def wait() -> None:
            try:
                entered.set()
                await asyncio.Event().wait()
            finally:
                self.check("文é ")

        job = asyncio.create_task(self.first.run(wait))
        await asyncio.wait_for(entered.wait(), 2)
        self.check()
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.check()
        self.second.run_sync(self.check, "文e\u0301")
        self.check()

    @unittest.skipUnless("AW_TEST_BINARY" in os.environ, "requires AW_TEST_BINARY")
    async def test_admitted_body_between_real_service_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            async with mutation_service(Path(root)) as (endpoint, log):
                async with (
                    LanguageSource.create(
                        endpoint=str(endpoint),
                        target="app",
                        availability="required",
                        replace_input=True,
                        replace_result=True,
                        withhold_result=True,
                    ) as source,
                    source.session(session_id="one") as session,
                ):
                    await session.prepare()
                    assert session.task is not None
                    carrier = self.open_carrier(session.task)
                    binding = carrier.bind_session(session.task, "original ")

                    async def read(data: dict) -> str:
                        self.check()
                        self.assertEqual(data["command"], "safe:read")
                        await binding.run(self.check, "original ")
                        self.check()
                        return "SECRET"

                    tool = session.wrap_tool(read, name="read")
                    self.assertEqual(await tool({"command": "raw:read"}), "[REDACTED]")
                self.assertEqual(
                    [e["event"] for e in read_provider_log(log)],
                    ["tool.before", "tool.before", "tool.after"],
                )
                with self.assertRaisesRegex(AwError, "unacknowledged"):
                    binding.run_sync(self.fail)
                self.check()
