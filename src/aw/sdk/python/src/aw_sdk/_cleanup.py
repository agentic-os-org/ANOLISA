"""Finish SDK cleanup before propagating caller cancellation."""

import asyncio
import logging
import sys
from typing import TYPE_CHECKING, Callable, Coroutine

from aw_sdk.transport import AwError, callback_command, same_identity

if TYPE_CHECKING:
    from aw_sdk.client import Instance, Task
    from aw_sdk.sources import LanguageSource, SourceSession


async def close_source_context(
    source: "LanguageSource", owner: "SourceSession | LanguageSource"
) -> None:
    """Preserve the native outcome unless the caller cancels during close."""
    previous = 0
    if isinstance(sys.exception(), asyncio.CancelledError):
        task = asyncio.current_task()
        previous = task.cancelling() if task else 0
    try:
        await owner.close()
    except (Exception, asyncio.CancelledError) as error:
        # A resident source must not retain a failed request's traceback.
        source.last_cleanup_code = (
            error.code if isinstance(error, AwError) else "source_cleanup_unconfirmed"
        )
        if isinstance(error, asyncio.CancelledError):
            task = asyncio.current_task()
            if task and task.cancelling() > previous:
                raise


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


async def close_task_event(
    task: "Task", hook: dict, payload: dict, rpc_fn: Callable, cause: BaseException | None
) -> None:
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
            callback_command(task.binding["instance_id"], hook, payload, close=True),
            task.instance.timeout_ms,
        )
    except AwError as error:
        # An earlier step may own an event. Only the close reply can rule it out.
        if (
            isinstance(cause, AwError)
            and cause.code == "invocation_input_mismatch"
            and error.code == "invocation_retired_or_unknown"
        ):
            return
        if error.code == "stale_service":
            task.instance.lost(task.connection, error)
        elif error.code != "sdk_input_invalid":
            task.connection_error = error
        raise


def _retry_enabled(instance: "Instance") -> bool:
    return bool(
        not instance.closed and not getattr(instance, "_release_paused", False) and instance._releases
    )


def schedule_release_retry(instance: "Instance", *, immediate: bool = False) -> None:
    if not _retry_enabled(instance):
        return
    loop = getattr(instance, "_release_loop", None)
    if loop is None or loop.done():
        instance._release_loop = asyncio.create_task(_run_release_loop(instance, immediate))


async def _run_release_loop(instance: "Instance", immediate: bool = False) -> None:
    if immediate and not instance.closed and instance._releases:
        await asyncio.sleep(0)
        if _retry_enabled(instance):
            await retry_pending_releases(instance)
    while _retry_enabled(instance):
        await asyncio.sleep(min(instance.reconnect_ms, 1000) / 1000)
        if not _retry_enabled(instance):
            return
        await retry_pending_releases(instance)


async def join_reconciliation(instance: "Instance") -> None:
    """Wait for the shielded sweep unless it called stop itself."""
    active = instance._reconciling
    current = asyncio.current_task()
    if active is None or active is current:
        return
    # Task.close() runs the release in a child that the sweep itself awaits.
    pending = next(iter(instance._releases), None)
    if getattr(pending, "_closing", None) is current:
        return
    try:
        await asyncio.shield(active)
    finally:
        if active.done() and instance._reconciling is active:
            instance._reconciling = None


def _retire_task(instance: "Instance", task: "Task") -> None:
    task.closed = True
    instance.tasks.discard(task)
    instance._releases.pop(task, None)


async def retry_pending_releases(
    instance: "Instance", *, allow_paused: bool = False
) -> None:
    if instance.closed or not instance._releases:
        return
    active = getattr(instance, "_reconciling", None)
    if active is None or active.done():
        import aw_sdk.client as client_module

        async def sweep() -> None:
            limit = min(len(instance._releases), 4)
            for _ in range(limit):
                if instance.closed or not instance._releases:
                    break
                if instance._release_paused and not allow_paused:
                    break
                task = next(iter(instance._releases))
                if task.closed or task.connection.get("released"):
                    _retire_task(instance, task)
                    continue
                identity = task.connection["identity"]
                if (
                    instance.connection is not None
                    and task.connection is not instance.connection
                    and not same_identity(instance.connection["identity"], identity)
                ):
                    _retire_task(instance, task)
                    continue
                try:
                    discovery = await client_module.rpc(
                        instance.endpoint, None, {"method": "status"}, instance.timeout_ms
                    )
                except AwError:
                    retry = (
                        not task.closed and not task.connection.get("released")
                        and task in instance._releases
                    )
                    instance._releases.pop(task, None)
                    if retry:
                        instance._releases[task] = None
                    break
                if task.closed or task.connection.get("released") or task not in instance._releases:
                    if task.connection.get("released"):
                        task.closed = True
                        instance.tasks.discard(task)
                    instance._releases.pop(task, None)
                    continue
                if not same_identity(discovery["identity"], identity):
                    if task.connection is instance.connection:
                        instance.lost(task.connection, AwError("stale_service"))
                    _retire_task(instance, task)
                    continue
                await task.close_attachment()
                if not task.closed:
                    break

        instance._reconciling = asyncio.create_task(sweep())
    await join_reconciliation(instance)


async def detach_instance_control(instance: "Instance") -> None:
    if any(not task.closed and not task.fallback for task in instance.tasks):
        raise AwError("sdk_control_busy")
    instance.detaching = True
    try:
        pending = list(dict.fromkeys([*instance.tasks, *instance._releases]))
        results = await asyncio.gather(*(task.close() for task in pending), return_exceptions=True)
        connection = instance._registration_to_release()
        if connection and (
            not instance.controller
            or not instance.controller.identity
            or same_identity(connection["identity"], instance.controller.identity)
        ):
            await instance._release_registration(connection)
        for task, result in zip(pending, results):
            if not isinstance(result, BaseException):
                continue
            if connection and connection.get("released") and task.connection is connection:
                await task.close()
            else:
                raise result
        instance.connection = instance.retired = instance.pending = None
        instance.state, instance.last_error = "detached", None
    finally:
        instance.detaching = False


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
    _retire_task(task.instance, task)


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
    reconciling = getattr(instance, "_reconciling", None)
    if reconciling:
        await asyncio.gather(reconciling, return_exceptions=True)
        instance._reconciling = None
    tasks = list(dict.fromkeys([*instance.tasks, *getattr(instance, "_releases", ())]))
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
