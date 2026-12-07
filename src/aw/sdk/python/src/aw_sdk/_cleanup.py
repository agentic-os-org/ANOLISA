"""Finish SDK cleanup before propagating caller cancellation."""

import asyncio
import logging
from typing import TYPE_CHECKING, Coroutine

from aw_sdk.transport import AwError

if TYPE_CHECKING:
    from aw_sdk.client import Instance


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
    unresolved = []
    try:
        await instance.stop()
    except (Exception, asyncio.CancelledError) as error:
        unresolved.append(error)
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
            if isinstance(error, AwError) and error.unavailable and not failed and not unresolved:
                # Offline shutdown is best effort. Retain the handle for a later close.
                logging.getLogger(__name__).warning("AW registration release pending")
                return
            unresolved.append(error)
        else:
            instance.connection = instance.retired = instance.pending = None
    for task, error in failed:
        if connection and connection.get("released") and task.connection is connection:
            # The acknowledged root drained these children. Finish local cleanup
            # without sending another child release to the Service.
            try:
                await task.close()
            except (Exception, asyncio.CancelledError) as failure:
                unresolved.append(failure)
        else:
            unresolved.append(error)
    if unresolved:
        raise unresolved[0]
