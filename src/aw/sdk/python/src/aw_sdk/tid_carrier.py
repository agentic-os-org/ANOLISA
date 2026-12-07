"""Attribute trusted Python tool execution to AW sessions on Linux (TID ABI v1)."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
import ctypes
import errno
from functools import wraps
import inspect
import json
import mmap
import os
import stat
import threading
from types import coroutine
from typing import Any, Callable, Self

from aw_sdk._tid_map import (
    AW_ROLE_AGENT_TOOL,
    AW_ROLE_HARNESS,
    AW_TID_ABI_VERSION,
    SIZE,
    SLOTS,
    STRIDE,
    check_atomics,
    check_map,
    claim,
    open_pin,
    open_private,
    store,
)
from aw_sdk._tid_streams import AsyncGeneratorSteps, GeneratorSteps, StreamLifetimes
from aw_sdk.client import Task
from aw_sdk.transport import AwError

__all__ = [
    "AW_TID_ABI_VERSION",
    "SLOTS",
    "STRIDE",
    "AW_ROLE_AGENT_TOOL",
    "AW_ROLE_HARNESS",
    "SessionSlotResolver",
    "TidCarrier",
]


class SessionSlotResolver:
    """Cache active slots for one atomic registry snapshot."""

    def __init__(self, path: str | os.PathLike) -> None:
        self.path = path
        self._snapshot = None
        self._rows = {}
        self._lock = threading.Lock()

    def _row(self, session_id, instance_id):
        with self._lock, os.fdopen(
            open_private(self.path, os.O_RDONLY), "rb"
        ) as source:
            # Rapid atomic replacements can reuse both an inode and its ctime.
            snapshot = source.read()
            if snapshot != self._snapshot:
                try:
                    registry = json.loads(snapshot)
                    if registry["version"] not in {
                        "aw-sec-session-registry/v1alpha1",
                        "aw-sec-session-registry/v1alpha2",
                    }:
                        raise ValueError()
                    rows = {}
                    used = set()
                    limit = registry["next_slot"]
                    if type(limit) is not int or not 1 <= limit <= 2**32:
                        raise ValueError()
                    for key, row in registry["sessions"].items():
                        slot = row["slot"]
                        if (
                            type(slot) is not int
                            or not 0 < slot < limit
                            or slot in used
                            or type(row["active"]) is not bool
                            or type(row.get("pending", False)) is not bool
                        ):
                            raise ValueError()
                        used.add(slot)
                        rows[key] = row
                except (KeyError, AttributeError, TypeError, ValueError) as error:
                    raise AwError("invalid_session_registry") from error
                self._rows, self._snapshot = rows, snapshot
            if instance_id is not None:
                return self._rows.get(f"{instance_id}\0{session_id}", self._rows.get(session_id))
            matches = [
                row for key, row in self._rows.items()
                if key == session_id or ("\0" in key and key.partition("\0")[2] == session_id)
            ]
            return matches[0] if len(matches) == 1 else None

    def has_binding(
        self,
        session_id,
        *,
        cwd,
        adapter,
        binding_id,
        instance_id,
        session_epoch,
        reject_conflict=False,
    ):
        """Check for this exact Provider reservation, including a pending notification."""
        try:
            row = self._row(session_id, instance_id)
        except FileNotFoundError:
            return False
        reserved = bool(
            row
            and (row["active"] or row.get("pending") is True)
            and row.get("cwd") == cwd
            and row.get("adapter") == adapter
            and row.get("binding_id") == binding_id
            and row.get("instance_id") == instance_id
            and row.get("session_epoch") == session_epoch
        )
        if reject_conflict and row is not None and not reserved:
            raise AwError("tid_carrier_binding_mismatch")
        return reserved

    def resolve(
        self,
        session_id: str,
        *,
        adapter: str | None = None,
        binding_id: str | None = None,
        instance_id: str | None = None,
        session_epoch: str | None = None,
        cwd: str | None = None,
    ) -> int:
        row = self._row(session_id, instance_id)
        if not row or not row["active"] or row.get("pending"):
            raise AwError("tid_carrier_session_unbound")
        for field, expected in (
            ("cwd", cwd),
            ("adapter", adapter),
            ("binding_id", binding_id),
            ("instance_id", instance_id),
            ("session_epoch", session_epoch),
        ):
            if expected is not None and row.get(field) != expected:
                raise AwError("tid_carrier_binding_mismatch")
        return row["slot"]


class TidCarrier:
    """Own a single shared mapping. Close after draining replies and worker jobs."""

    def __init__(
        self, fd: int, resolver: SessionSlotResolver, *, translate_eperm: bool = False
    ) -> None:
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode):
            if info.st_size != SIZE:
                raise AwError("tid_carrier_invalid_size")
        else:
            check_map(fd)
        self.resolver = resolver
        self.translate_eperm = translate_eperm
        self._tgid = os.getpid()
        self._request = ContextVar("aw_tid_session", default=0)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._streams = StreamLifetimes(self._check, self._lock)
        self._threads = {}
        self._active = 0
        self._loops = {}
        self._region = mmap.mmap(
            fd, SIZE, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE
        )
        try:
            self._region.madvise(mmap.MADV_DONTFORK)
            self._base = ctypes.addressof(ctypes.c_char.from_buffer(self._region))
            check_atomics(self._base)
        except BaseException:
            self._region.close()
            raise

    @classmethod
    def from_fd(cls, fd: int, resolver: SessionSlotResolver, **options: Any) -> Self:
        """Borrow a writable BPF array or regular shared file descriptor."""
        return cls(fd, resolver, **options)

    @classmethod
    def from_mmap_file(
        cls, path: str | os.PathLike, resolver: SessionSlotResolver, **options: Any
    ) -> Self:
        fd = open_private(path, os.O_RDWR)
        try:
            return cls.from_fd(fd, resolver, **options)
        finally:
            os.close(fd)

    @classmethod
    def from_bpf_pin(
        cls, path: str | os.PathLike, resolver: SessionSlotResolver, **options: Any
    ) -> Self:
        fd = open_pin(path)
        try:
            return cls(fd, resolver, **options)
        finally:
            os.close(fd)

    def _check(self) -> None:
        if os.getpid() != self._tgid:
            raise AwError("tid_carrier_forked")
        if self._region.closed:
            raise AwError("tid_carrier_closed")

    def bind_request(
        self, session_id: str, **identity: str
    ) -> Callable[[], AbstractContextManager]:
        """Resolve once and return a context factory for this reply's native pulls."""
        self._check()
        slot = self.resolver.resolve(session_id, **identity)
        if type(slot) is not int or not 0 < slot < 2**32:
            raise AwError("tid_carrier_invalid_session_slot")

        @contextmanager
        def bound():
            self._check()
            token = self._request.set(slot)
            try:
                yield
            finally:
                self._request.reset(token)

        return bound

    def request(self, session_id: str) -> AbstractContextManager:
        """Bind the calling context for one admitted request."""
        return self.bind_request(session_id)()

    def _tool_request(self, task: Task, session_id: str, session_epoch: str):
        self._check()
        if not isinstance(task, Task) or not task._active_scope():
            raise AwError("tid_carrier_session_unacknowledged")
        identity = dict(
            cwd=task.cwd,
            adapter=task.instance.capabilities.get("adapter"),
            binding_id=task.instance.target,
            instance_id=task.connection["handle"]["binding"]["instance_id"],
            session_epoch=session_epoch,
        )
        if any(not isinstance(v, str) or not v.strip() for v in (session_id, *identity.values())):
            raise AwError("tid_carrier_binding_mismatch")
        try:
            bound = self.bind_request(session_id, **identity)
        except FileNotFoundError as error:
            raise AwError("tid_carrier_session_unbound") from error
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            self.install_executor()
        return bound()

    def run_tool(
        self, task: Task, session_id: str, session_epoch: str, function: Callable,
        /, *args: Any, **kwargs: Any,
    ) -> Any:
        """Run one eager tool on the Scope that registered the session.

        Await an async function's result. Admission runs when execution begins.
        Keep the Scope and carrier open through completion of all tool work.
        An active registry row proves identity only, not kernel policy readiness.
        """
        call = function if inspect.isroutine(function) else getattr(function, "__call__", None)
        if not callable(function) or any(
            inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn)
            for fn in (function, call)
        ):
            raise AwError("tid_carrier_unsupported_tool")

        def eager(result):
            if inspect.isawaitable(result) or isinstance(result, (Iterator, AsyncIterator)):
                if inspect.iscoroutine(result):
                    result.close()
                raise AwError("tid_carrier_unsupported_tool")
            return result

        if inspect.iscoroutinefunction(function) or inspect.iscoroutinefunction(call):

            async def run():
                with self._tool_request(task, session_id, session_epoch):
                    slot = self._session()
                    result = await self._await(slot, function, *args, **kwargs)
                    with self._scope(slot):
                        return eager(result)

            return run()

        with self._tool_request(task, session_id, session_epoch), self._scope(self._session()):
            return eager(function(*args, **kwargs))

    def _register(self) -> int:
        tid = threading.get_native_id()
        index = tid % SLOTS
        thread = threading.current_thread()
        address = self._base + index * STRIDE
        previous = self._threads.get(index)
        if previous is thread:
            return address
        if previous is not None:
            if previous.is_alive() or ctypes.c_uint64.from_address(address + 8).value:
                raise AwError("tid_carrier_slot_collision")
            store(address, 0, 3)
            del self._threads[index]
        if not claim(address, (self._tgid << 32) | tid):
            raise AwError("tid_carrier_slot_collision")
        self._threads[index] = thread
        return address

    def release_thread(self) -> None:
        """Release the current thread's idle row before a long-lived thread exits."""
        self._check()
        with self._lock:
            self._check()
            index = threading.get_native_id() % SLOTS
            if self._streams.jobs or getattr(self._local, "depth", 0):
                raise AwError("tid_carrier_busy")
            if self._threads.get(index) is threading.current_thread():
                store(self._base + index * STRIDE, 0, 3)
                del self._threads[index]

    @contextmanager
    def _scope(self, slot):
        self._check()  # A forked child must never acquire an inherited mutex.
        with self._lock:
            self._check()
            address = self._register() + 8
            previous = getattr(self._local, "slot", 0)
            self._local.slot = slot
            self._local.depth = getattr(self._local, "depth", 0) + 1
            self._active += 1
            store(address, (slot << 32) | AW_ROLE_AGENT_TOOL if slot else 0, 3)
        try:
            yield
        except PermissionError as error:
            if self.translate_eperm and error.errno == errno.EPERM:
                raise AwError("tid_carrier_policy_denied") from error
            raise
        finally:
            self._check()
            with self._lock:
                store(
                    address, (previous << 32) | AW_ROLE_AGENT_TOOL if previous else 0, 3
                )
                self._local.slot = previous
                self._local.depth -= 1
                self._active -= 1

    def _session(self) -> int:
        self._streams.check()
        slot = self._request.get()
        if not slot:
            raise AwError("tid_carrier_session_unbound")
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
            yield from GeneratorSteps(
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

            async def child():
                nonlocal started
                started = True
                result = await self._await_in(slot, None, step, lambda: coro)
                # A Task returns its coroutine's value after exactly one await.
                if inspect.isawaitable(result):
                    return result
                with step():
                    return self._result(result, slot)

            def close_unstarted(_task=None):
                # Cancellation before the first step leaves the input untouched.
                # Its close can run a finalizer if the caller primed it.
                if not started:
                    with step(), self._scope(slot):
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
            loop.set_task_factory(task_factory)
            loop.run_in_executor = submit
            self._loops[loop] = (original, submit, prior_factory, task_factory)

    def close(self) -> None:
        if os.getpid() != self._tgid:
            raise AwError("tid_carrier_forked")
        with self._lock:
            if self._region.closed:
                return
            if self._active or self._streams.jobs or self._streams.stream_tasks:
                raise AwError("tid_carrier_busy")
            for loop, (original, submit, prior_factory, factory) in self._loops.items():
                if loop.run_in_executor is submit:
                    loop.run_in_executor = original
                if loop.get_task_factory() is factory:
                    loop.set_task_factory(prior_factory)
            self._loops.clear()
            for index in self._threads:
                store(self._base + index * STRIDE, 0, 3)
            self._threads.clear()
            self._region.close()
