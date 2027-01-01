"""Drive each Python tool step inside the selected thread publication scope."""

import asyncio
import os
import threading
from collections.abc import AsyncGenerator, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps
import inspect
from types import coroutine
from typing import Any, Callable

from aw_sdk._tid_streams import AsyncGeneratorSteps, GeneratorSteps, StreamLifetimes
from aw_sdk.transport import AwError

_ADMISSION_ERRORS = (
    "tid_carrier_session_unacknowledged",
    "tid_carrier_binding_mismatch",
    "tid_carrier_cleanup_fenced",
    "tid_carrier_stream_closed",
)


class _ScopeLost(BaseException):
    """Unwind a suspended tool without entering its ordinary error handlers."""


class AdmittedSteps(GeneratorSteps):
    """Check admission on entry and unwind a suspended tool on Scope loss."""

    _started = False
    _failure: AwError | None = None

    def _step(self, name: str, *args: Any) -> Any:
        with self.enter(), ExitStack() as stack:
            if self._failure is None:
                try:
                    stack.enter_context(self.carrier._scope(self.slot))
                    self._started = True
                except AwError as error:
                    if not self._started or error.code not in _ADMISSION_ERRORS:
                        raise
                    self._failure = error
                    if name != "throw" or not isinstance(
                        args[0], asyncio.CancelledError
                    ):
                        name, args = "throw", (_ScopeLost(),)
            if self._failure is not None:
                # Only the suspended coroutine can enter its cleanup scope.
                stack.enter_context(
                    self.carrier._scope(self.carrier._close_slot(self.slot))
                )
            try:
                return self.invoke(name, *args)
            except BaseExceptionGroup as group:
                if self._failure is None:
                    raise
                lost, others = group.split(_ScopeLost)
                if lost is None:
                    raise
                raise (others or self._failure) from None
            except (StopIteration, _ScopeLost):
                if self._failure is not None:
                    raise self._failure from None
                raise


class ThreadExecution:
    """Share scheduling and stream ownership across independent table formats."""

    _await_steps = GeneratorSteps

    def __init__(self):
        self._tgid = os.getpid()
        self._request = ContextVar("aw_tid_session", default=0)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._streams = StreamLifetimes(self._check, self._lock)
        self._active = 0
        self._loops = {}

    def _bound(self, slot):
        @contextmanager
        def bound():
            self._check()
            token = self._request.set(slot)
            try:
                yield
            finally:
                self._request.reset(token)

        return bound

    def _session(self) -> int:
        self._streams.check()
        slot = self._request.get()
        if not slot:
            raise AwError("tid_carrier_session_unbound")
        return slot

    def _close_slot(self, slot):
        return slot

    def _await(self, slot, invoke, /, *args, **kwargs):
        return self._await_in(slot, None, nullcontext, invoke, *args, **kwargs)

    @coroutine
    def _await_in(self, slot, context, enter, invoke, /, *args, **kwargs):
        # Python's await protocol also accepts a plain iterator from __await__.
        # Enter that method, including any synchronous setup, inside a tool step.
        def drive():
            value = invoke(*args, **kwargs)
            iterator = value if inspect.isgenerator(value) else value.__await__()
            return (yield from iterator)

        return (
            yield from self._await_steps(
                drive(), self, slot, context=context, enter=enter
            )
        )

    def _async_generator(self, factory):
        async def stream_steps(*args, **kwargs):
            stream = factory(*args, **kwargs)
            step, argument = stream.asend, None
            while True:
                try:
                    item = await step(argument)
                except StopAsyncIteration:
                    return
                try:
                    argument = yield item
                    step = stream.asend
                except GeneratorExit:
                    await stream.aclose()
                    raise
                except BaseException as error:
                    step, argument = stream.athrow, error

        return stream_steps

    def _result(self, result, slot):
        if isinstance(result, AsyncGenerator):
            return AsyncGeneratorSteps(result, self, slot, track=True)
        if inspect.isawaitable(result):

            async def resolve():
                value = await self._await(slot, lambda: result)
                return self._result(value, slot)

            return resolve()
        if isinstance(result, Generator):
            return GeneratorSteps(result, self, slot, track=True)
        return result

    def manage_stream(self, stream, **options):
        """Close orphaned tool streams at this public iteration boundary."""
        return self._streams.manage(stream, **options)

    def wrap(self, function: Callable) -> Callable:
        """Wrap a tool body while retaining the kind used by native dispatch."""
        owner = getattr(function, "_aw_tid_carrier", None)
        if getattr(function, "_aw_tid_wrapper", None) is function:
            if owner is self:
                return function
            raise AwError("tid_carrier_already_wrapped")

        # A later application decorator can retain this callable in its closure.
        # Shutdown detaches only wrappers installed by the plugin.
        attached = True

        def detach():
            nonlocal attached
            attached = False

        call = (
            function
            if inspect.isroutine(function)
            else getattr(function, "__call__", function)
        )
        if inspect.isasyncgenfunction(function) or inspect.isasyncgenfunction(call):

            def factory(*args, **kwargs):
                stream = function(*args, **kwargs)
                if attached:
                    return AsyncGeneratorSteps(
                        stream, self, self._session(), track=True
                    )
                return stream

            wrapped = wraps(function)(self._async_generator(factory))
        elif inspect.isgeneratorfunction(function) or inspect.isgeneratorfunction(call):

            @wraps(function)
            def wrapped(*args, **kwargs):
                stream = function(*args, **kwargs)
                if attached:
                    stream = GeneratorSteps(stream, self, self._session(), track=True)
                return (yield from stream)

        elif inspect.iscoroutinefunction(function) or inspect.iscoroutinefunction(call):

            @wraps(function)
            async def wrapped(*args, **kwargs):
                if not attached:
                    return await function(*args, **kwargs)
                slot = self._session()
                result = await self._await(slot, function, *args, **kwargs)
                return self._result(result, slot)

        else:

            @wraps(function)
            def wrapped(*args, **kwargs):
                if not attached:
                    return function(*args, **kwargs)
                slot = self._session()
                with self._scope(slot):
                    return self._result(function(*args, **kwargs), slot)

        wrapped._aw_tid_wrapper = wrapped
        wrapped._aw_tid_detach = detach
        wrapped._aw_tid_carrier = self
        return wrapped

    def install_executor(self) -> None:
        """Propagate actual tool submissions on the current asyncio loop."""
        self._check()
        loop = asyncio.get_running_loop()
        original = loop.run_in_executor
        prior_factory = loop.get_task_factory()
        for hook in (original, prior_factory):
            owner = getattr(hook, "_aw_tid_carrier", None)
            if owner is not None and owner is not self:
                raise AwError("tid_carrier_executor_in_use")
        if loop in self._loops:
            _, submit, _, factory = self._loops[loop]
            if original is not submit or prior_factory is not factory:
                raise AwError("tid_carrier_executor_in_use")
            return

        @contextmanager
        def bound(slot, owners):
            token = self._request.set(slot)
            try:
                with self._streams.activate(owners):
                    yield
            finally:
                self._request.reset(token)

        def create(target_loop, coro, kwargs):
            if prior_factory is not None:
                return prior_factory(target_loop, coro, **kwargs)
            return asyncio.Task(coro, loop=target_loop, **kwargs)

        def task_factory(target_loop, coro, **kwargs):
            slot = getattr(self._local, "slot", 0)
            if not slot:
                return create(target_loop, coro, kwargs)
            if not asyncio.iscoroutine(coro):
                with self._scope(0):
                    return create(target_loop, coro, kwargs)

            owners = self._streams.owners.get()
            started = False

            def step():
                return bound(slot, owners)

            def start() -> Any:
                nonlocal started
                started = True
                return coro

            async def child():
                result = await self._await_in(slot, None, step, start)
                # A Task returns its coroutine's value after exactly one await.
                if inspect.isawaitable(result):
                    return result
                with step():
                    return self._result(result, slot)

            def close_unstarted(_task=None):
                # Cancellation before the first step leaves the input untouched.
                # Its close can run a finalizer if the caller primed it.
                if not started:
                    with step(), ExitStack() as stack:
                        try:
                            stack.enter_context(self._scope(slot))
                        except AwError as error:
                            if error.code not in _ADMISSION_ERRORS:
                                raise
                            stack.enter_context(self._scope(self._close_slot(slot)))
                        wrapped.close()
                        close = getattr(coro, "close", None)
                        if callable(close):
                            close()

            wrapped = child()
            try:
                self._streams.check()
                with self._scope(0):
                    task = create(target_loop, wrapped, kwargs)
            except BaseException:
                close_unstarted()
                raise
            if task.done():
                close_unstarted()
            else:
                task.add_done_callback(close_unstarted)
            self._streams.retain(task, consume_error=False)
            return task

        def submit(executor, function, *args):
            slot = getattr(self._local, "slot", 0)
            if not slot:
                return original(executor, function, *args)
            self._streams.check()
            if executor is not None and not isinstance(executor, ThreadPoolExecutor):
                raise AwError("tid_carrier_executor_unsupported")

            owners = self._streams.owners.get()

            def worker():
                with bound(slot, owners), self._scope(slot):
                    self._streams.check()
                    return function(*args)

            # Pool threads may be created lazily here. Start them as Harness;
            # only the submitted job belongs to this session.
            with self._scope(0):
                return original(executor, worker)

        task_factory._aw_tid_carrier = submit._aw_tid_carrier = self
        with self._lock:
            self._check()
            for prior in tuple(self._loops):
                if prior.is_closed():
                    self._remove_loop(prior)
            loop.set_task_factory(task_factory)
            loop.run_in_executor = submit
            self._loops[loop] = (original, submit, prior_factory, task_factory)

    def _remove_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        original, submit, prior_factory, factory = self._loops.pop(loop)
        if loop.run_in_executor is submit:
            loop.run_in_executor = original
        if loop.get_task_factory() is factory:
            loop.set_task_factory(prior_factory)

    def _uninstall(self):
        if self._active or self._streams.jobs or self._streams.stream_tasks:
            raise AwError("tid_carrier_busy")
        for loop in tuple(self._loops):
            self._remove_loop(loop)
