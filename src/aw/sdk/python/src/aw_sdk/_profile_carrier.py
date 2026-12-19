"""Bind a host-owned thread carrier only for synchronous profile tools."""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterable, Callable
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any

from aw_sdk._source_helpers import tool_executed
from aw_sdk.transport import AwError

if TYPE_CHECKING:
    from aw_sdk._profile_stream import _Request
    from aw_sdk.client import Task
    from aw_sdk.profile_source import ProfileSource
    from aw_sdk.session_carrier import SessionCarrier
    from aw_sdk.tid_carrier import TidCarrier

    ThreadCarrier = SessionCarrier | TidCarrier
else:
    ThreadCarrier = Any

Epoch = str | Callable[[str], str]


def is_deferred(value: Any) -> bool:
    return (
        inspect.isawaitable(value)
        or isinstance(value, AsyncIterable)
        or hasattr(type(value), "__next__")
        or hasattr(type(value), "__anext__")
    )


def dispose_after_failure(
    value: Any,
    failure: BaseException,
    source: ProfileSource,
    request: _Request,
    admission: ExitStack,
) -> None:
    """Keep the original restoration failure while the call still owns cleanup."""
    from aw_sdk._profile_call import _reject_deferred, _reject_foreign_future

    try:
        if inspect.iscoroutine(value):
            value.close()
        elif is_deferred(value):
            _reject_foreign_future(value, source, request, admission)
            source._sync(_reject_deferred(value))
    except BaseException as cleanup:  # noqa: BLE001 - The caller re-raises the carrier failure.
        if (
            isinstance(cleanup, AwError)
            and cleanup.code == "source_target_call_shape_mismatch"
        ):
            return
        if cleanup is not failure and failure.__cause__ is None:
            BaseException.__cause__.__set__(failure, cleanup)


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
        task: Task,
        session_id: str,
        fn: Callable,
        returned: list[Any],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        generation = epoch(session_id) if callable(epoch) else epoch
        if inspect.iscoroutine(generation):
            generation.close()
            raise AwError("tid_carrier_binding_mismatch")

        # ProfileSource owns deferred-result rejection, cancellation and drain.
        # Return control to it only after the carrier has restored the thread.
        entered = False
        native_failed = False
        native_error: BaseException | None = None
        result: Any = None

        def native() -> None:
            nonlocal entered, native_failed, native_error, result
            entered = True
            try:
                result = fn(*args, **kwargs)
            except BaseException as error:
                native_failed = True
                native_error = error
                raise

        try:
            run(task, session_id, generation, native)
        except BaseException as error:
            if not entered or (native_failed and error is native_error):
                raise
            with tool_executed():
                if not native_failed:
                    returned.append(result)
                elif native_error is not None:
                    tail = error
                    seen = {id(tail)}
                    while tail.__cause__ is not None and id(tail.__cause__) not in seen:
                        tail = tail.__cause__
                        seen.add(id(tail))
                    if id(native_error) not in seen:
                        # Preserve existing causes even if the writer forbids attribute writes.
                        BaseException.__cause__.__set__(tail, native_error)
                raise
        return result

    return invoke
