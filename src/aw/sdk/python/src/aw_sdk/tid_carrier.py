"""Attribute trusted Python tool execution to AW sessions on Linux (TID ABI v1)."""

import asyncio
from contextlib import AbstractContextManager, contextmanager
import ctypes
import errno
import json
import mmap
import os
import threading
from typing import Any, Callable, Self

from aw_sdk._tid_execution import ThreadExecution
from aw_sdk._tid_map import (
    AW_ROLE_AGENT_TOOL,
    AW_ROLE_HARNESS,
    AW_TID_ABI_VERSION,
    SLOTS,
    STRIDE,
    check_atomics,
    claim,
    map_region,
    open_pin,
    open_private,
    store,
)
from aw_sdk.client import Task
from aw_sdk.session_carrier import _async_tool, _eager, _tool_identity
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


class TidCarrier(ThreadExecution):
    """Own a single shared mapping. Close after draining replies and worker jobs."""

    def __init__(
        self, fd: int, resolver: SessionSlotResolver, *, translate_eperm: bool = False
    ) -> None:
        self.resolver = resolver
        self.translate_eperm = translate_eperm
        super().__init__()
        self._threads = {}
        self._region = map_region(fd)
        try:
            self._region.madvise(mmap.MADV_DONTFORK)
            self._base = ctypes.addressof(ctypes.c_char.from_buffer(self._region))
            check_atomics(self._base)
        except BaseException:
            self._region.close()
            raise

    @classmethod
    def from_fd(cls, fd: int, resolver: SessionSlotResolver, **options: Any) -> Self:
        """Borrow a writable BPF array or private fixture FD during construction."""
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

        return self._bound(slot)

    def request(self, session_id: str) -> AbstractContextManager:
        """Bind the calling context for one admitted request."""
        return self.bind_request(session_id)()

    def _tool_request(self, task: Task, session_id: str, session_epoch: str):
        self._check()
        identity = _tool_identity(task, session_id, session_epoch)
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
        if _async_tool(function):

            async def run():
                with self._tool_request(task, session_id, session_epoch):
                    slot = self._session()
                    result = await self._await(slot, function, *args, **kwargs)
                    with self._scope(slot):
                        return _eager(result)

            return run()

        with self._tool_request(task, session_id, session_epoch), self._scope(self._session()):
            return _eager(function(*args, **kwargs))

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

    def close(self) -> None:
        if os.getpid() != self._tgid:
            raise AwError("tid_carrier_forked")
        with self._lock:
            if self._region.closed:
                return
            self._uninstall()
            for index in self._threads:
                store(self._base + index * STRIDE, 0, 3)
            self._threads.clear()
            self._region.close()
