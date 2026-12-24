"""Bind one trusted host dispatch to one QwenPaw reply and its tool steps."""

import asyncio
import errno
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from aw_sdk._tid_execution import ThreadExecution
from aw_sdk._tid_streams import GeneratorSteps
from aw_sdk.client import Task
from aw_sdk.session_carrier import _async_tool, _eager, _task_binding
from aw_sdk.sight_session_writer import SessionKeyIdentity, SightSessionWriter, _digest
from aw_sdk.transport import AwError


@dataclass(eq=False, repr=False)
class _Reply:
    session_id: str
    key: str
    scope: Any = None
    active: bool = True


@dataclass(eq=False, repr=False)
class _Tool:
    reply: _Reply
    target: str
    cwd: str
    task: Task | None = None
    binding: dict | None = None
    identity: SessionKeyIdentity | None = None

    def marker(self) -> SessionKeyIdentity:
        # A resident plugin can defer Scope admission until the first tool.
        scope = self.reply.scope
        if (
            not self.reply.active
            or getattr(scope, "closed", False)
            or getattr(scope, "unavailable", False)
        ):
            raise AwError("tid_carrier_session_unacknowledged")
        task = scope if isinstance(scope, Task) else getattr(scope, "task", None)
        identity = _task_binding(task)
        if (
            identity["adapter"] != "qwenpaw"
            or identity["binding_id"] != self.target
            or identity["cwd"] != self.cwd
        ):
            raise AwError("tid_carrier_binding_mismatch")
        marker = SessionKeyIdentity(identity["instance_id"], self.reply.key)
        if self.task is None:
            self.task, self.binding, self.identity = task, task.binding, marker
        elif (
            self.task is not task
            or self.binding is not task.binding
            or self.identity != marker
        ):
            raise AwError("tid_carrier_session_unacknowledged")
        return marker


@dataclass(frozen=True)
class _Closing:
    """Only close/aclose can use the last admitted identity between yields."""

    tool: _Tool

    def marker(self):
        return self.tool.identity or self.tool.marker()


class _ScopeLost(BaseException):
    """Unwind a suspended tool without entering its ordinary error handlers."""


class _SightSteps(GeneratorSteps):
    # Only this suspended coroutine may unwind under its original marker.
    # New calls and captured callbacks must still pass Scope admission.
    _marker = None
    _failure = None

    def _step(self, name, *args):
        with self.enter():
            if self._failure is None:
                try:
                    self._marker = self.slot.marker()
                except AwError as error:
                    if self._marker is None:
                        raise
                    self._failure = error
                    if name != "throw" or not isinstance(
                        args[0], asyncio.CancelledError
                    ):
                        name, args = "throw", (_ScopeLost(),)
            with self.carrier._scope(self.slot, self._marker):
                try:
                    return self.invoke(name, *args)
                except BaseExceptionGroup as group:
                    if self._failure is None:
                        raise
                    lost, others = group.split(_ScopeLost)
                    if lost is None:
                        raise
                    raise (others or self._failure) from None
                except (StopIteration, _ScopeLost):
                    if self._failure is not None:
                        raise self._failure from None
                    raise


class SightCarrier(ThreadExecution):
    """Use the delegated v3 writer with the plugin's native tool middleware."""

    _await_steps = _SightSteps

    def __init__(self) -> None:
        super().__init__()
        self._writer: SightSessionWriter | None = None
        self._reply = ContextVar("aw_sight_reply", default=None)
        self._replies = 0
        self._closed = False
        self._failed = False

    def attach(self, writer: SightSessionWriter) -> None:
        """Accept a writer once the host knows the admitted AW instance."""
        self._check()
        with self._lock:
            self._check()
            if self._writer is not None or not isinstance(writer, SightSessionWriter):
                raise AwError("tid_carrier_invalid_writer")
            self._writer = writer

    def _check(self) -> None:
        self._check_process()
        if self._closed:
            raise AwError("tid_carrier_closed")
        if self._failed:
            raise AwError("tid_carrier_publication_failed")

    @contextmanager
    def request(self, session_id: str, session_key: str) -> Iterator[None]:
        """Keep the original key through reply consumption, including stream close."""
        self._check()
        if not isinstance(session_id, str) or not session_id.strip():
            raise AwError("invalid_session_id")
        _digest(session_key)
        reply = _Reply(session_id, session_key)
        with self._lock:
            self._check()
            if self._writer is None:
                raise AwError("tid_carrier_invalid_writer")
            self._replies += 1
        token = self._reply.set(reply)
        try:
            yield
        finally:
            reply.active = False
            self._reply.reset(token)
            self._check_process()
            with self._lock:
                self._replies -= 1

    def _current(self, session_id):
        self._check()
        reply = self._reply.get()
        if not reply or not reply.active or reply.session_id != session_id:
            raise AwError("tid_carrier_binding_mismatch")
        return reply

    def _attach(self, session_id, scope):
        reply = self._current(session_id)
        if reply.scope is not None:
            raise AwError("tid_carrier_binding_mismatch")
        reply.scope = scope

    def bind_request(self, session_id, *, adapter, binding_id, cwd):
        """Capture this tool's reply before the native dispatch can yield."""
        reply = self._current(session_id)
        if adapter != "qwenpaw" or reply.scope is None:
            raise AwError("tid_carrier_session_unacknowledged")
        return self._bound(_Tool(reply, binding_id, cwd))

    def _close_slot(self, slot):
        return _Closing(slot) if isinstance(slot, _Tool) else slot

    def _publish(self, marker):
        if self._writer is None:
            raise AwError("tid_carrier_invalid_writer")
        if self._writer._publish(marker, stack=self) is not True:
            raise AwError("tid_carrier_publication_failed")

    @contextmanager
    def _scope(self, slot, marker=None):
        self._check()
        previous = getattr(self._local, "slot", None)
        previous_marker = getattr(self._local, "marker", None)
        with self._lock:
            self._check()
            if slot and marker is None:
                marker = slot.marker()
            if slot or previous:
                self._publish(marker)
            # Child tasks and callbacks always revalidate the original tool.
            self._local.slot = slot.tool if isinstance(slot, _Closing) else slot
            self._local.marker = marker
            self._active += 1
        try:
            yield
        except PermissionError as error:
            if error.errno == errno.EPERM:
                raise AwError("tid_carrier_policy_denied") from error
            raise
        finally:
            self._check_process()
            with self._lock:
                self._local.slot = previous
                self._local.marker = previous_marker
                self._active -= 1
                if previous or slot:
                    try:
                        self._publish(previous_marker)
                    except BaseException:
                        # The worker is unsafe for further dispatch after a lost restore.
                        self._failed = True
                        if slot:
                            self._publish(None)
                        raise

    def capture(self, callback: Callable) -> Callable:
        """Bind a synchronous callback for call_soon or a direct pool submission."""
        self._check()
        slot = getattr(self._local, "slot", None)
        if not slot or _async_tool(callback):
            raise AwError("tid_carrier_unsupported_tool")
        owners = self._streams.owners.get()

        def run(*args, **kwargs):
            with self._streams.activate(owners), self._bound(slot)():
                self._streams.check()
                with self._scope(slot):
                    return _eager(callback(*args, **kwargs))

        return run

    def _check_process(self):
        if os.getpid() != self._tgid:
            raise AwError("tid_carrier_forked")

    def close(self) -> None:
        """Drain the plugin and all submitted work before closing the writer."""
        self._check_process()
        with self._lock:
            if self._closed:
                return
            if self._replies:
                raise AwError("tid_carrier_busy")
            self._uninstall()
            if self._writer is not None:
                self._writer.close()
            self._closed = True
