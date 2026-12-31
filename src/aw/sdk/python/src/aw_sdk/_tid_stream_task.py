"""Run one async stream's protocol and finalization on the same asyncio Task."""

import asyncio
from contextvars import copy_context

from .transport import AwError


class StreamTask:
    def __init__(self, lifetimes, stream, advance, finish, *, context=None):
        self.lifetimes = lifetimes
        self.stream = stream
        self.advance = advance
        self.finish = finish
        self.context = copy_context() if context is None else context
        self.commands = asyncio.Queue()
        self.task = None
        self.active = None
        self.executing = None
        self.cancel_sent = False
        self.closing = False
        self.deadline = None

    def _start(self):
        if self.task is None:
            self.task = asyncio.create_task(self._run(), context=self.context)
            try:
                self.lifetimes.retain(self.task, stream=True)
            except BaseException:
                self.task.cancel()
                raise

    def _request_close(self):
        if not self.closing:
            self.closing = True
            if self.task is not None:
                self.lifetimes.retain(self.task)
            self.commands.put_nowait(None)

    def abandon(self):
        # A regular tool can return an already-open async iterator. Its last
        # reference may be dropped by an executor thread between pulls.
        if self.task is None or self.closing:
            return
        try:
            self.lifetimes.check_process()
        except AwError:
            return
        loop = self.task.get_loop()
        try:
            loop.call_soon_threadsafe(self._request_close)
        except RuntimeError:
            if not loop.is_closed():
                raise

    async def _deliver(self, name, args, reply):
        self.executing = reply
        try:
            item = await self.advance(name, args)
        except BaseException as error:
            reply.set_exception(error)
            # The caller may have left after a cleanup timeout.
            reply.exception()
            # Protocol errors such as asend(value) before the first yield can
            # leave a native generator (or a custom stream) open for later use.
            return (
                not isinstance(error, Exception)
                or isinstance(error, StopAsyncIteration)
                or getattr(self.stream, "ag_frame", True) is None
            )
        finally:
            self.executing = None
            self.cancel_sent = False
        reply.set_result(item)
        return False

    async def _next_command(self):
        if not self.commands.empty():
            return self.commands.get_nowait(), 0
        # A tool timer cancels only the stream Task. Loop shutdown cancels
        # the inbox Task as well, so it also closes a stream parked at yield.
        inbox = asyncio.create_task(self.commands.get())
        pending_cancels = 0
        while True:
            try:
                return await asyncio.shield(inbox), pending_cancels
            except asyncio.CancelledError:
                if inbox.cancelled() or inbox.cancelling():
                    return None, pending_cancels
                asyncio.current_task().uncancel()
                pending_cancels += 1

    async def _run(self):
        task = asyncio.current_task()
        pending_cancels = 0
        try:
            while True:
                command, deferred = await self._next_command()
                pending_cancels += deferred
                if command is not None and command[2].cancelled():
                    continue
                # A yield is synchronous. Resume with the caller's actual
                # send, throw or close before cancellation reaches an await.
                for _ in range(pending_cancels):
                    task.cancel()
                if command is None or await self._deliver(*command):
                    return
                pending_cancels = 0
                del command
        finally:
            self.closing = True
            with self.lifetimes.cleanup(self.deadline):
                await self.finish()
            if pending_cancels:
                # A synchronous terminal step can exit its timeout without
                # suspending. Before Python 3.13 uncancel() leaves that cancel
                # queued. Keep it from replacing the finished protocol result.
                try:
                    await asyncio.sleep(0)
                except asyncio.CancelledError:
                    pass

    async def close(self, *, cancel=False):
        self.lifetimes.check_process()
        deadline = self.lifetimes._budget()
        self.deadline = (
            min(deadline, self.deadline) if self.deadline is not None else deadline
        )
        if cancel and not self.closing:
            self._cancel_pull()
        self._request_close()
        self._start()
        await self.lifetimes._join(self.task, self.deadline)

    def _cancel_pull(self, message=None):
        if self.executing is not None:
            if not self.cancel_sent:
                self.cancel_sent = True
                self.task.cancel(message)
        elif self.active is not None and not self.active.done():
            self.active.cancel(message)

    async def pull(self, name, args):
        self.lifetimes.check_process()
        if self.active is not None and not self.active.done():
            raise RuntimeError("async generator is already running")
        if self.closing:
            raise StopAsyncIteration
        reply = asyncio.get_running_loop().create_future()
        self.commands.put_nowait((name, args, reply))
        self._start()
        self.active = reply
        try:
            if not reply.done():
                await asyncio.wait({reply})
            return reply.result()
        except asyncio.CancelledError as error:
            if reply.done():
                self._request_close()
                raise
            self.deadline = self.lifetimes._budget()
            self._cancel_pull(error.args[0] if error.args else None)
            try:
                # Native iterators may adopt cancellation as a terminal chunk.
                result = await self.lifetimes._join(reply, self.deadline)
            except BaseException:
                self._request_close()
                raise
            self.deadline = None
            return result
        finally:
            if self.active is reply:
                self.active = None
            if self.closing:
                await self.close()
