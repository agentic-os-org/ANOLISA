"""Run bounded synchronous file operations on an application-owned thread."""

import asyncio
from collections.abc import AsyncIterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
import errno
from functools import partial

from aw_sdk import AwError


def _invoke(pool, mark, operation):
    operation_error = None

    def call():
        nonlocal operation_error
        try:
            result = operation()
        except BaseException as error:
            operation_error = error
            raise
        if isinstance(result, AsyncIterable):
            raise AwError("tid_carrier_unsupported_tool")
        return result

    try:
        return mark(call)
    except BaseException as error:
        # TidCarrier can translate the operation's EPERM after a policy denial.
        denied = (
            isinstance(error, AwError)
            and error.code == "tid_carrier_policy_denied"
            and isinstance(operation_error, PermissionError)
            and operation_error.errno == errno.EPERM
            and error.__cause__ is operation_error
        )
        # A carrier failure can leave the marker in an unknown state.
        # Stop this thread before it starts another queued job.
        if error is not operation_error and not denied:
            pool.shutdown(wait=False, cancel_futures=True)
        raise


async def _submit(pool, context, mark, operation):
    loop = asyncio.get_running_loop()
    done = asyncio.Event()
    job = pool.submit(context.run, _invoke, pool, mark, operation)
    job.add_done_callback(lambda _: loop.call_soon_threadsafe(done.set))

    # A running job still owns its Scope and file locks after caller cancellation.
    cancelled = None
    while not done.is_set():
        try:
            await done.wait()
        except asyncio.CancelledError as error:
            job.cancel()
            cancelled = error
    if cancelled:
        raise cancelled
    return job.result()


@contextmanager
def tool_worker(run_tool):
    """Share one private worker across calls to a synchronous carrier."""
    with ThreadPoolExecutor(max_workers=1) as pool:

        def run(task, session_id, epoch, operation, /, *args, **kwargs):
            mark = partial(run_tool, task, session_id, epoch)
            return _submit(
                pool, copy_context(), mark, partial(operation, *args, **kwargs)
            )

        yield run
