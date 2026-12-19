"""Bind a host-owned thread carrier only for synchronous profile tools."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from aw_sdk._source_helpers import tool_executed
from aw_sdk.transport import AwError

if TYPE_CHECKING:
    from aw_sdk.client import Task
    from aw_sdk.session_carrier import SessionCarrier
    from aw_sdk.tid_carrier import TidCarrier

    ThreadCarrier = SessionCarrier | TidCarrier

Epoch = str | Callable[[str], str]


def bind(carrier: ThreadCarrier | None, epoch: Epoch | None) -> Callable | None:
    """Resolve the dispatch epoch from the admitted session ID on the caller."""
    if carrier is None and epoch is None:
        return None
    from aw_sdk.session_carrier import SessionCarrier

    if isinstance(carrier, SessionCarrier):
        run = carrier.run_tool_sync
    else:
        from aw_sdk.tid_carrier import TidCarrier

        if not isinstance(carrier, TidCarrier):
            raise AwError("source_profile_invalid")
        run = carrier.run_tool
    if not callable(epoch) and not (isinstance(epoch, str) and epoch.strip()):
        raise AwError("source_profile_invalid")

    def invoke(
        task: Task, session_id: str, fn: Callable, /, *args: Any, **kwargs: Any
    ) -> Any:
        generation = epoch(session_id) if callable(epoch) else epoch
        if inspect.iscoroutine(generation):
            generation.close()
            raise AwError("tid_carrier_binding_mismatch")

        # ProfileSource owns deferred-result rejection, cancellation and drain.
        # Return control to it only after the carrier has restored the thread.
        pending = object()
        result: Any = pending

        def native() -> None:
            nonlocal result
            result = fn(*args, **kwargs)

        try:
            run(task, session_id, generation, native)
        except BaseException:
            if result is pending:
                raise
            with tool_executed():
                if inspect.iscoroutine(result):
                    result.close()
                raise
        return result

    return invoke
