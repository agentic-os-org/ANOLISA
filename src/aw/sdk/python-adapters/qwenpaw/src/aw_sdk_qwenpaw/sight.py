"""Bind one trusted host dispatch to one QwenPaw reply and its tool steps."""

import errno
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from aw_sdk.client import Task
from aw_sdk.session_carrier import _TaskScope, _task_binding
from aw_sdk.sight_session_writer import SessionKeyIdentity, SightSessionCarrier, _digest
from aw_sdk.transport import AwError


@dataclass(eq=False, repr=False)
class _Reply:
    session_id: str
    key: str
    scope: Any = None
    active: bool = True
    admission: _TaskScope | None = None


@dataclass(eq=False, repr=False)
class _Tool:
    reply: _Reply
    target: str
    cwd: str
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
        if self.reply.admission is None:
            self.reply.admission = _TaskScope(task)
        elif self.reply.admission.task is not task:
            raise AwError("tid_carrier_session_unacknowledged")
        self.reply.admission.check()
        self.identity = marker
        return marker


@dataclass(frozen=True)
class _Closing:
    """Only close/aclose can use the last admitted identity between yields."""

    tool: _Tool

    def marker(self) -> SessionKeyIdentity:
        return self.tool.identity or self.tool.marker()


class SightCarrier(SightSessionCarrier):
    """Use the delegated v3 writer with the plugin's native tool middleware."""

    def __init__(self) -> None:
        super().__init__()
        self._reply: ContextVar[_Reply | None] = ContextVar(
            "aw_sight_reply", default=None
        )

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
            self._pending += 1
        token = self._reply.set(reply)
        try:
            yield
        finally:
            reply.active = False
            self._reply.reset(token)
            self._check_process()
            with self._lock:
                self._pending -= 1

    def _current(self, session_id: str) -> _Reply:
        self._check()
        reply = self._reply.get()
        if not reply or not reply.active or reply.session_id != session_id:
            raise AwError("tid_carrier_binding_mismatch")
        return reply

    def _attach(self, session_id: str, scope: Any) -> None:
        reply = self._current(session_id)
        if reply.scope is not None:
            raise AwError("tid_carrier_binding_mismatch")
        reply.scope = scope
        if isinstance(scope, Task):
            reply.admission = _TaskScope(scope)

    def bind_request(
        self, session_id: str, *, adapter: str, binding_id: str, cwd: str
    ) -> Callable:
        """Capture this tool's reply before the native dispatch can yield."""
        reply = self._current(session_id)
        if adapter != "qwenpaw" or reply.scope is None:
            raise AwError("tid_carrier_session_unacknowledged")
        return self._bound(_Tool(reply, binding_id, cwd))

    def _close_slot(self, slot: Any) -> Any:
        return _Closing(slot) if isinstance(slot, _Tool) else super()._close_slot(slot)

    @contextmanager
    def _scope(self, slot: Any) -> Iterator[None]:
        # Only explicit stream close and suspended cleanup keep the last mark.
        marker = None
        if isinstance(slot, _Closing):
            marker, slot = slot.marker(), slot.tool
        try:
            with super()._scope(slot, marker):
                yield
        except PermissionError as error:
            if error.errno == errno.EPERM:
                raise AwError("tid_carrier_policy_denied") from error
            raise
