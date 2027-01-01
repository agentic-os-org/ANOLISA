"""Scope the identity of an admitted tool to its native operation."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from aw_sdk.client import Task


@dataclass(frozen=True, slots=True)
class ExecutionContext:
    """Read-only identifiers for the current tool call."""

    task_id: str
    session_id: str
    call_id: str
    tool_name: str


@dataclass
class _Step:
    identity: ExecutionContext | None


_current: ContextVar[_Step | None] = ContextVar("aw_tool_execution", default=None)


def current_execution_context() -> ExecutionContext | None:
    """Return the identity during native tool execution, or None outside it."""
    step = _current.get()
    return step.identity if step is not None else None


def admitted_task_id(task: Task | None) -> str | None:
    """The Service uses the acknowledged child Scope ID as its task ID."""
    if task is None or not task._active_scope() or task.binding is None:
        return None
    return task.binding["instance_id"]


@contextmanager
def tool_execution(
    task_id: str | None, session_id: str, call_id: str, tool_name: str
) -> Iterator[None]:
    """Mask an outer tool during fallback and revoke copies when the step ends."""
    identity = (
        ExecutionContext(task_id, session_id, call_id, tool_name) if task_id else None
    )
    step = _Step(identity)
    token = _current.set(step)
    try:
        yield
    finally:
        step.identity = None
        _current.reset(token)
