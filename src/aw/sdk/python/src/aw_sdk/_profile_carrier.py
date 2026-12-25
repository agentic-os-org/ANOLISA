"""Bind synchronous profile tools to their host thread and drain deferred results."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterable, Callable
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any

from aw_sdk._source_helpers import tool_executed
from aw_sdk.transport import AwError

if TYPE_CHECKING:
    from aw_sdk._profile_call import Invocation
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


def _reject_foreign_future(
    value: Any, source: ProfileSource, request: _Request, admission: ExitStack
) -> None:
    if not asyncio.isfuture(value) or value.get_loop() is source._loop:
        return
    try:
        caller_loop = asyncio.get_running_loop()
    except RuntimeError:  # A synchronous target may run outside an event loop.
        caller_loop = None
    owner_loop = value.get_loop()

    with tool_executed():
        if value.done():
            if not value.cancelled():
                value.result()
        elif caller_loop is not owner_loop or value is not asyncio.current_task():
            # A stopped loop may resume later. Transfer admission to the Task
            # before queueing cancellation, without making the caller wait.
            pending = admission.pop_all()

            def settled(future: asyncio.Future) -> None:
                with pending, source._lock:
                    request.cleanup_tasks.discard(future)
                    if not future.cancelled():
                        error = future.exception()
                        if request.cleanup_error is None:
                            request.cleanup_error = error

            def cancel() -> None:
                if value.done():
                    settled(value)
                else:
                    with source._lock:
                        request.cleanup_tasks.add(value)
                    value.add_done_callback(settled)
                    value.cancel()

            if caller_loop is owner_loop:
                cancel()
            else:
                try:
                    owner_loop.call_soon_threadsafe(cancel)
                except RuntimeError as error:
                    pending.close()
                    raise AwError("source_cleanup_unconfirmed") from error
        raise AwError("source_target_call_shape_mismatch")


async def _dispose_deferred(value: Any) -> None:
    if asyncio.isfuture(value):
        value.cancel()
        try:
            await value
        except asyncio.CancelledError:
            if not value.cancelled():
                raise
        return
    aclose = getattr(value, "aclose", None)
    if callable(aclose):
        await aclose()
    elif callable(close := getattr(value, "close", None)):
        close()


async def _reject_deferred(value: Any) -> None:
    # Preserve caller cancellation while the request still owns native cleanup.
    if value is not asyncio.current_task():
        cleanup = asyncio.create_task(_dispose_deferred(value))
        cancelled = None
        while not cleanup.done():
            try:
                await asyncio.wait((cleanup,))
            except asyncio.CancelledError as error:
                cancelled = error
        try:
            cleanup.result()
        finally:
            if cancelled is not None:
                raise cancelled
    raise AwError("source_target_call_shape_mismatch")


def dispose_after_failure(
    value: Any,
    failure: BaseException,
    source: ProfileSource,
    request: _Request,
    admission: ExitStack,
    call: Invocation,
) -> None:
    """Keep the original restoration failure while the call still owns cleanup."""
    try:
        if inspect.iscoroutine(value):
            value.close()
        elif is_deferred(value):
            _reject_foreign_future(value, source, request, admission)
            source._sync(_reject_deferred(value), call, after=True)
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
        native_error: BaseException | None = None
        result: Any = None

        def native() -> None:
            nonlocal entered, native_error, result
            entered = True
            try:
                result = fn(*args, **kwargs)
            except BaseException as error:
                native_error = error
                raise

        try:
            run(task, session_id, generation, native)
        except BaseException as error:
            if not entered or error is native_error:
                raise
            with tool_executed():
                if native_error is None:
                    returned.append(result)
                else:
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
