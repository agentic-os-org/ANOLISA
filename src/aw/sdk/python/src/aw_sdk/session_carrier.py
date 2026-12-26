"""Publish the original dispatch identity on the thread that executes a tool."""

import inspect
import os
import threading
from collections.abc import AsyncIterable, Callable, Iterator
from typing import Any, Generic, NamedTuple, TypeVar

from aw_sdk.client import Task
from aw_sdk.transport import AwError

__all__ = ["SessionCarrier", "SessionIdentity"]


class SessionIdentity(NamedTuple):
    """The SDK instance and the session generation supplied at dispatch."""

    instance_id: str
    session_id: str
    session_epoch: str


def _task_binding(task: Task) -> dict[str, str]:
    if not isinstance(task, Task) or not task._active_scope():
        raise AwError("tid_carrier_session_unacknowledged")
    identity = {
        "cwd": task.cwd,
        "adapter": task.instance.capabilities.get("adapter"),
        "binding_id": task.instance.target,
        "instance_id": task.connection["handle"]["binding"]["instance_id"],
    }
    if any(not isinstance(v, str) or not v.strip() for v in identity.values()):
        raise AwError("tid_carrier_binding_mismatch")
    return identity


def _tool_identity(task: Task, session_id: str, session_epoch: str):
    identity = _task_binding(task)
    if any(
        not isinstance(v, str) or not v.strip() for v in (session_id, session_epoch)
    ):
        raise AwError("tid_carrier_binding_mismatch")
    identity["session_epoch"] = session_epoch
    return identity


def _async_tool(function: Callable) -> bool:
    call = (
        function if inspect.isroutine(function) else getattr(function, "__call__", None)
    )
    if not callable(function) or any(
        inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn)
        for fn in (function, call)
    ):
        raise AwError("tid_carrier_unsupported_tool")
    return inspect.iscoroutinefunction(function) or inspect.iscoroutinefunction(call)


def _eager(result):
    if inspect.isawaitable(result) or isinstance(result, (Iterator, AsyncIterable)):
        if inspect.iscoroutine(result):
            result.close()
        raise AwError("tid_carrier_unsupported_tool")
    return result


_Marker = TypeVar("_Marker")


class _SyncPublication(Generic[_Marker]):
    def __init__(self) -> None:
        self._pid = os.getpid()
        self._local = threading.local()
        self._failed = False

    def _write(
        self, publish: Callable[[_Marker | None], bool], marker: _Marker | None
    ) -> None:
        if os.getpid() != self._pid:
            raise AwError("tid_carrier_forked")
        result = publish(marker)
        if result is not True:
            if inspect.iscoroutine(result):
                result.close()
            raise AwError("tid_carrier_publication_failed")

    def _check_tool(self, function: Callable) -> None:
        if self._failed:
            raise AwError("tid_carrier_publication_failed")
        if _async_tool(function):
            raise AwError("tid_carrier_unsupported_tool")

    def _run(
        self,
        publish: Callable[[_Marker | None], bool],
        marker: _Marker,
        function: Callable,
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        previous = getattr(self._local, "marker", None)
        self._write(publish, marker)
        self._local.marker = marker
        try:
            return _eager(function(*args, **kwargs))
        finally:
            self._local.marker = previous
            try:
                self._write(publish, previous)
            except BaseException:
                # A failed restore leaves the current thread's state unknown.
                self._failed = True
                raise


class SessionCarrier(_SyncPublication[SessionIdentity]):
    """Use a trusted synchronous writer on a runtime-owned tool thread."""

    def __init__(self, publish: Callable[[SessionIdentity | None], bool]) -> None:
        if _async_tool(publish):
            raise AwError("tid_carrier_invalid_writer")
        super().__init__()
        self._publish = publish

    def run_tool_sync(
        self,
        task: Task,
        session_id: str,
        session_epoch: str,
        function: Callable,
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Call a synchronous leaf and restore the previous thread marker."""
        self._check_tool(function)
        identity = _tool_identity(task, session_id, session_epoch)
        marker = SessionIdentity(identity["instance_id"], session_id, session_epoch)
        return self._run(self._publish, marker, function, *args, **kwargs)
