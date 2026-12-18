"""Carry a resident producer Scope over one admitted SDK Task.

Managed resident bridges reach the Service through the ``aw scope`` command. A
cooperative worker uses the same producer contract over its SDK connection, so
the native bridge keeps its invocation ledger, drain and result adoption while
the SDK owns admission, acknowledgement, renewal and release.
"""

import asyncio
import os
import sys
from collections.abc import Callable
from typing import Any

from aw_sdk._cleanup import drain, raise_cleanup
from aw_sdk.admission import Admission
from aw_sdk.client import Instance
from aw_sdk.transport import AwError

__all__ = ["TaskScope"]


class TaskScope:
    """The installed native client owns this Task until its callbacks drain."""

    def __init__(
        self,
        instance: Instance,
        timeout_ms: int,
        install: Callable,
        *,
        before_open: Callable[[], None] | None = None,
    ) -> None:
        self.instance = instance
        self.timeout_ms = timeout_ms
        self.install = install
        self.before_open = before_open
        self.admission: Admission | None = None
        self.handle: dict | None = None
        self.closed = False
        self.closing: asyncio.Task | None = None
        self._invocations: set[tuple[int, str]] = set()
        self._drained = asyncio.Event()
        self.failed = False
        self.on_failure: Callable[[BaseException], None] | None = None
        self.watch = None
        self.invocation_limit = 0
        self.submission_sequence: int | None = None
        self._submission_lock = asyncio.Lock()
        self.pid = os.getpid()

    def check(self, *, cleanup: bool = False) -> None:
        if self.pid != os.getpid() or self.closed or self.handle is None:
            raise RuntimeError("SDK scope is closed, unbound or inherited across fork")
        if not cleanup:
            if self.closing is not None:
                raise RuntimeError("SDK scope is closing")
            if self.failed:
                raise RuntimeError("AW scope bridge validity failed")
            if self.watch is not None:
                self.watch.check()

    async def open(
        self, cwd: str, environment: dict[str, str], *, acknowledge: bool = True
    ) -> None:
        if self.closing is not None:
            raise RuntimeError("SDK scope is closing or closed")
        if self.before_open is not None:
            self.before_open()
        self.admission = Admission(
            self.instance,
            events=list(self.instance.capabilities["events"]),
            timeout_ms=self.timeout_ms,
            cwd=cwd,
            environment=environment,
            install=self.install,
        )
        await self.admission.prepare()
        self.handle = {"binding": self.admission.task.binding}
        if acknowledge:
            await self.acknowledge()

    async def call(self, method: str, **fields: Any) -> dict:
        return await self.admission.task.call(
            {"method": method, "instance_id": self.handle["binding"]["instance_id"], **fields}
        )

    async def acknowledge(self) -> None:
        self.check()
        limits = await self.call("enable_invocations")
        self.invocation_limit = limits["invocations_per_binding"]
        self.watch = await self.admission.task.watch_scope(on_failure=self.invalidate)
        if self.watch.policy_revision != self.admission.routes["policy_revision"]:
            raise RuntimeError("AW Scope revision changed during admission")

    def invalidate(self, error: BaseException) -> None:
        if not self.failed:
            self.failed = True
            if self.on_failure is not None:
                self.on_failure(error)

    async def validate(self) -> None:
        self.check()
        await self.watch.validate()
        self.check()

    async def _enable_submissions(self) -> None:
        try:
            await self.call("enable_submissions")
        except asyncio.CancelledError as error:
            self.invalidate(error)
            raise
        except AwError as error:
            if error.request_sent:
                self.invalidate(error)
            raise
        self.submission_sequence = 0

    async def next_submission(self) -> str:
        self.check()
        async with self._submission_lock:
            self.check()
            if self.submission_sequence is None:
                # Settle a sent request even if its first caller is cancelled.
                await drain(self._enable_submissions())
                self.check()
            if self.submission_sequence >= (1 << 64) - 1:
                raise RuntimeError("AW submission sequence exhausted")
            self.submission_sequence += 1
            return str(self.submission_sequence)

    async def invoke_native(
        self, hook: dict, payload: dict, *, drain_on_failure: bool = True
    ) -> tuple[int, bytes, bytes]:
        """Run one step; without ``drain_on_failure`` the caller closes the event."""
        task = self.admission.task
        if hook.get("close_event"):
            await task.close_event(hook, payload)
            return 0, b"", b""
        await self.validate()
        if not drain_on_failure:
            return await task._invoke_step(hook, payload)
        return await task.invoke_native(hook, payload)

    async def emit(self, event: str, payload: dict) -> dict[str, str]:
        """Emit an installed semantic callback through this acknowledged Scope."""
        await self.validate()
        return await self.admission.task.emit(event, payload)

    async def register(
        self, sequence: int, call_id: str, name: str, arguments: Any
    ) -> None:
        await self.validate()
        # Count the registration RPC itself so release cannot overtake it.
        key = (sequence, call_id)
        if key in self._invocations:
            raise RuntimeError("AW invocation already registered")
        self._invocations.add(key)
        self._drained.clear()
        try:
            await self.call(
                "register_invocation",
                sequence=sequence,
                call_id=call_id,
                tool_name=name,
                input=arguments,
            )
        except BaseException:
            self._retire(key)
            raise

    def _retire(self, key: tuple[int, str]) -> None:
        self._invocations.discard(key)
        if not self._invocations:
            self._drained.set()

    async def finish(self, sequence: int, call_id: str) -> None:
        # The Service can retire the invocation before the caller sees its reply.
        await drain(self._finish(sequence, call_id))

    async def _finish(self, sequence: int, call_id: str) -> None:
        self.check(cleanup=True)
        result = await self.call(
            "finish_invocation", sequence=sequence, call_id=call_id
        )
        if not result or result.get("retired") is not True:
            raise AwError("invalid_response")
        self._retire((sequence, call_id))

    async def close(self) -> None:
        if self.closing is None:
            self.closing = asyncio.create_task(self._close())
        # Cancellation can already be unwinding through this caller's finally block.
        primary = sys.exception()
        try:
            await drain(self.closing)
        except TimeoutError as error:
            if isinstance(primary, asyncio.CancelledError):
                raise_cleanup([primary, error])
            raise

    async def _close(self) -> None:
        try:
            if self._invocations:
                async with asyncio.timeout(self.timeout_ms / 1000):
                    await self._drained.wait()
        finally:
            try:
                if self.admission is not None:
                    await self.admission.close()
            finally:
                self.closed = True
