"""Finish SDK cleanup before propagating caller cancellation."""

import asyncio
import logging
from typing import TYPE_CHECKING, Callable, Coroutine

from aw_sdk.transport import AwError, same_identity

if TYPE_CHECKING:
    from aw_sdk.client import Instance, Task


def fresh_error(error: BaseException) -> Exception:
    """Return a traceback-free copy so repeated admissions never retain old frames."""
    if isinstance(error, AwError):
        return AwError(
            error.code,
            unavailable=error.unavailable,
            request_sent=error.request_sent,
        )
    try:
        copy = type(error)(*error.args)
        if isinstance(copy, Exception):
            return copy
    except Exception:
        pass
    return AwError("attachment_failed")


async def close_task_event(task: "Task", hook: dict, payload: dict, rpc_fn: Callable) -> None:
    """Drain an interrupted event without poisoning healthy sibling Tasks on transport faults."""
    if task._closing:
        await asyncio.shield(task._closing)
        return
    if (
        not task.binding
        or task.closed
        or task in task.instance._releases
        or task.fallback
        or task.connection_error
    ):
        return
    try:
        await rpc_fn(
            task.instance.endpoint,
            task.connection["identity"],
            {
                "method": "sdk_callback",
                "instance_id": task.binding["instance_id"],
                "event": hook["event"],
                "step_id": hook["step"],
                "native_input": payload,
                "close": True,
            },
            task.instance.timeout_ms,
        )
    except AwError as error:
        if error.code == "stale_service":
            task.instance.lost(task.connection, error)
        elif error.code != "sdk_input_invalid":
            task.connection_error = error
        raise


async def release_task(task: "Task", rpc_fn: Callable) -> None:
    if task.watch is not None:
        await task.watch.close()
    if task.binding and not task.connection.get("released"):
        identity = task.connection["identity"].copy()
        scope_id = task.binding["instance_id"]
        uncertain = task._uncertain_release
        try:
            if uncertain and not same_identity(uncertain[0], identity):
                raise AwError("stale_service")
            await rpc_fn(
                task.instance.endpoint,
                identity,
                {"method": "release_instance", "instance_id": scope_id},
                task.instance.timeout_ms,
            )
        except AwError as error:
            if (error.unavailable and error.request_sent) or error.code == "instance_release_timeout":
                task._uncertain_release = (identity, scope_id)
            already_released = (
                error.code == "unknown_instance" and uncertain == (identity, scope_id)
            )
            lost_connection = task.connection is not task.instance.connection and (
                error.unavailable or error.code == "stale_service"
            )
            if not (already_released or lost_connection):
                raise
    task.closed = True
    task.instance.tasks.discard(task)
    task.instance._releases.pop(task, None)


async def drain(operation: Coroutine | asyncio.Task) -> None:
    cleanup = asyncio.ensure_future(operation)
    cancelled = None
    while not cleanup.done():
        try:
            await asyncio.wait((cleanup,))
        except asyncio.CancelledError as error:
            cancelled = cancelled or error
    try:
        cleanup.result()
    finally:
        if cancelled is not None:
            raise cancelled from None


async def shutdown(instance: "Instance") -> None:
    """Run every cleanup stage, then raise the earliest unresolved failure."""
    stopped = released = None
    try:
        await instance.stop()
    except (Exception, asyncio.CancelledError) as error:
        stopped = error
    if instance._connecting:
        await asyncio.gather(instance._connecting, return_exceptions=True)
        instance._connecting = None
    tasks = list(instance.tasks)
    results = await asyncio.gather(*(task.close() for task in tasks), return_exceptions=True)
    failed = [(task, error) for task, error in zip(tasks, results) if isinstance(error, BaseException)]
    connection = instance._registration_to_release()
    instance.state = "closed"
    if connection:
        try:
            await instance._release_registration(connection)
        except (Exception, asyncio.CancelledError) as error:
            released = error
        else:
            instance.connection = instance.retired = instance.pending = None
    children = []
    for task, error in failed:
        if connection and connection.get("released") and task.connection is connection:
            # The acknowledged root drained these children. Finish local cleanup
            # without sending another child release to the Service.
            try:
                await task.close()
            except (Exception, asyncio.CancelledError) as failure:
                children.append(failure)
        else:
            children.append(error)
    if (isinstance(released, AwError) and released.unavailable
            and stopped is None and not children):
        # Offline shutdown is best effort. Retain the handle for a later close.
        logging.getLogger(__name__).warning("AW registration release pending")
        return
    raise_cleanup([stopped, *children, released])


def raise_cleanup(failures: list[BaseException | None]) -> None:
    """Cancellation first, then stage order; later failures are logged by category only."""
    errors = [error for error in failures if error is not None]
    if not errors:
        return
    first = next((e for e in errors if isinstance(e, asyncio.CancelledError)), errors[0])
    for error in errors:
        if error is not first:
            code = error.code if isinstance(error, AwError) else type(error).__name__
            logging.getLogger(__name__).warning("AW cleanup error suppressed cause=%s", code)
    raise first
