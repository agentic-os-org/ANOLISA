"""Track native tool stream ownership across nested public async iterators."""

import asyncio
from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, copy_context

from ._tid_stream_task import StreamTask
from .transport import AwError

# Match the resident adapter's upper bound for async cleanup.
_CLEANUP_TIMEOUT = 60


class _Owner:
    def __init__(self, lifetimes):
        self.lifetimes = lifetimes
        self.streams = {}
        self.closed = False

    async def drain(self):
        first_error = None
        while True:
            self.lifetimes.check_process()
            with self.lifetimes.lock:
                if not self.streams:
                    self.closed = True
                    break
                proxy, _ = self.streams.popitem()
            try:
                await proxy.finish()
            except BaseException as error:
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error


class StreamLifetimes:
    def __init__(self, check_process, lock):
        self.check_process = check_process
        self.lock = lock
        self.owners = ContextVar("aw_tid_stream_owners", default=())
        self.deadline = ContextVar("aw_tid_cleanup_deadline", default=None)
        self.jobs = set()
        self.stream_tasks = set()
        self.fenced = False

    def _budget(self):
        return (
            self.deadline.get() or asyncio.get_running_loop().time() + _CLEANUP_TIMEOUT
        )

    def retain(self, job, *, stream=False, consume_error=True):
        """Keep the mapping and Task alive until the stream has finished."""
        self.check_process()
        retained = self.stream_tasks if stream else self.jobs
        with self.lock:
            self.check_process()
            if job in retained or job.done():
                return
            retained.add(job)

        def finished(done):
            if consume_error and not done.cancelled():
                done.exception()
            with self.lock:
                retained.discard(done)

        job.add_done_callback(finished)

    @contextmanager
    def cleanup(self, deadline):
        # Finalization can start on stream exhaustion or garbage collection,
        # before any caller asks to join it.
        self.retain(asyncio.current_task())
        deadline = (
            min(deadline, self._budget()) if deadline is not None else self._budget()
        )
        token = self.deadline.set(deadline)
        timer = asyncio.get_running_loop().call_at(deadline, self._fence)
        try:
            yield
        finally:
            timer.cancel()
            self.deadline.reset(token)

    def _fence(self):
        self.fenced = True

    async def _join(self, job, deadline):
        """Bound the waiter and fence dispatch if cleanup is still in flight."""
        self.check_process()
        if job.done():
            return job.result()
        self.retain(job)
        cancelled = False
        loop = asyncio.get_running_loop()
        while not job.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                self.fenced = True
                raise AwError("tid_carrier_cleanup_timeout")
            try:
                await asyncio.wait({job}, timeout=remaining)
            except asyncio.CancelledError:
                cancelled = True
        result = job.result()
        if cancelled:
            raise asyncio.CancelledError()
        return result

    def check(self):
        if self.fenced:
            raise AwError("tid_carrier_cleanup_fenced")
        if any(owner.closed for owner in self.owners.get()):
            raise AwError("tid_carrier_stream_closed")

    @contextmanager
    def activate(self, owners):
        token = self.owners.set(owners)
        try:
            yield
        finally:
            self.owners.reset(token)

    async def manage(self, stream, enter=nullcontext, close=None):
        # Associate each proxy with every enclosing boundary. A framework may
        # drop its own intermediate generator without explicitly closing it.
        self.check_process()
        owner = _Owner(self)
        owners = (*self.owners.get(), owner)

        async def advance(name, args):
            with self.activate(owners), enter():
                self.check()
                if name == "__anext__":
                    return await anext(stream)
                method = getattr(stream, name, None)
                if method is None and name == "athrow":
                    raise args[0]
                return await method(*args)

        async def cleanup():
            with self.activate(owners), enter():
                try:
                    if close is None:
                        await stream.aclose()
                    else:
                        await close(stream)
                finally:
                    await owner.drain()

        driver = StreamTask(self, stream, advance, cleanup)
        try:
            name, args = "__anext__", ()
            while True:
                try:
                    item = await driver.pull(name, args)
                except StopAsyncIteration:
                    return
                try:
                    value = yield item
                    name, args = (
                        ("__anext__", ()) if value is None else ("asend", (value,))
                    )
                except GeneratorExit:
                    raise
                except BaseException as error:
                    name, args = "athrow", (error,)
        finally:
            await driver.close()


class _Steps:
    def __init__(
        self, stream, carrier, slot, *, track=False, context=None, enter=nullcontext
    ):
        self.stream, self.carrier, self.slot = stream, carrier, slot
        self.enter = enter
        self.tracked = track
        self.owners = carrier._streams.owners.get() if track else ()
        # A generator may create ContextVar tokens across a yield. Resume it in
        # the same context even when an enclosing reply has to join its cleanup.
        self.context = copy_context() if track else context
        self.closed = False
        if self.owners:
            self.carrier._check()
            # An executor worker can register as the event loop drains its reply.
            with carrier._streams.lock:
                carrier._streams.check()
                for owner in self.owners:
                    owner.streams[self] = None

    def check_pull(self):
        if self.tracked and self.carrier._streams.fenced:
            raise AwError("tid_carrier_cleanup_fenced")

    def invoke(self, name, *args):
        method = getattr(self.stream, name)
        if self.context is not None:
            return self.context.run(method, *args)
        return method(*args)

    def discard(self):
        self.closed = True
        if self.owners:
            with self.carrier._streams.lock:
                for owner in self.owners:
                    owner.streams.pop(self, None)
                self.owners = ()


class GeneratorSteps(_Steps, Generator):
    def _step(self, name, *args):
        if self.closed:
            raise StopIteration
        self.check_pull()
        try:
            with self.enter(), self.carrier._scope(self.slot):
                return self.invoke(name, *args)
        except StopIteration:
            self.discard()
            raise

    def __next__(self):
        return self._step("__next__")

    def send(self, value):
        return self._step("send", value)

    def throw(self, *error):
        return self._step("throw", *error)

    def close(self):
        if not self.closed:
            target = self.carrier._close_slot(self.slot)
            with self.enter(), self.carrier._scope(target):
                result = self.invoke("close")
            self.discard()
            return result

    async def finish(self):
        self.close()


class AsyncGeneratorSteps(_Steps, AsyncGenerator):
    def __init__(self, stream, carrier, slot, **options):
        super().__init__(stream, carrier, slot, **options)

        def advance(name, args):
            target = carrier._close_slot(slot) if name == "aclose" else slot
            return carrier._await(target, lambda: getattr(stream, name)(*args))

        self.driver = StreamTask(
            carrier._streams,
            stream,
            advance,
            lambda: advance("aclose", ()),
            context=self.context,
        )

    def __del__(self):
        if hasattr(self, "driver"):
            self.driver.abandon()

    async def _step(self, name, *args):
        if self.closed:
            raise StopAsyncIteration
        self.check_pull()
        try:
            return await self.driver.pull(name, args)
        finally:
            if self.driver.closing:
                self.discard()

    def __anext__(self):
        return self._step("__anext__")

    def asend(self, value):
        return self._step("asend", value)

    def athrow(self, *error):
        return self._step("athrow", *error)

    async def aclose(self):
        if (
            self.driver.active is not None
            and not self.driver.active.done()
            and not self.driver.closing
        ):
            raise RuntimeError("async generator is already running")
        await self.driver.close()
        self.discard()

    async def finish(self):
        await self.driver.close(cancel=True)
        self.discard()
