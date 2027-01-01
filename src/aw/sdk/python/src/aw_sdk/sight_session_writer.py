"""Opt-in writer for the AgentSight session carrier v3 candidate on Linux."""

import array
import ctypes
import hashlib
import json
import mmap
import os
import platform
import socket
import struct
import threading
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, NamedTuple, Self, TypeGuard, Unpack
from uuid import UUID

from aw_sdk._tid_execution import AdmittedSteps, ThreadExecution
from aw_sdk._tid_map import (
    SLOTS,
    advance,
    check_atomics,
    claim,
    load,
    map_region,
    store,
)
from aw_sdk.client import Task
from aw_sdk.deployment import SightDeployment, sight_enabled, sight_peer_uid
from aw_sdk.session_carrier import (
    _SyncPublication,
    _TaskScope,
    _async_tool,
    _eager,
    _task_binding,
)
from aw_sdk.transport import AwError

_STRIDE = 64


class SessionKeyIdentity(NamedTuple):
    """The admitted AW instance and the original session key."""

    instance_id: str
    session_key: str


def _valid_id(text: object) -> TypeGuard[str]:
    return (
        isinstance(text, str)
        and bool(text.strip())
        and not any(unicodedata.category(c) in ("Cc", "Cs") for c in text)
    )


def _digest(text: str) -> bytes:
    if not _valid_id(text):
        raise AwError("tid_carrier_binding_mismatch")
    raw = text.encode("utf-8")
    if len(raw) > 256:
        raise AwError("tid_carrier_binding_mismatch")
    return hashlib.sha256(b"agentsight/session-carrier/v3\0" + raw).digest()


def _valid_uuid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return bool(parsed.int) and str(parsed) == value


def _status(handoff: list) -> dict:
    if (
        not isinstance(handoff, list)
        or len(handoff) != 4
        or handoff[:3] != [3, SLOTS, _STRIDE]
        or not isinstance(handoff[3], dict)
        or handoff[3].get("carrier_abi") != 3
    ):
        raise AwError("tid_carrier_invalid_abi")
    return handoff[3]


@contextmanager
def _receive_map(peer: socket.socket) -> Iterator[tuple[int, list]]:
    fds = array.array("i")
    data, control, flags, _ = peer.recvmsg(
        4096, socket.CMSG_SPACE(fds.itemsize), socket.MSG_CMSG_CLOEXEC
    )
    try:
        for level, kind, value in control:
            if (level, kind) == (socket.SOL_SOCKET, socket.SCM_RIGHTS):
                fds.frombytes(value)
        if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or len(fds) != 1:
            raise AwError("tid_carrier_invalid_handoff")
        try:
            handoff = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            raise AwError("tid_carrier_invalid_handoff") from None
        yield fds[0], handoff
    finally:
        # Alignment padding can accommodate a second FD even in a one-FD buffer.
        for fd in fds:
            os.close(fd)


class SightSessionWriter(_SyncPublication[SessionKeyIdentity]):
    """Bind a verified array to one SDK instance."""

    def __init__(
        self,
        fd: int,
        handoff: list,
        *,
        registration_id: str,
        aw_instance_id: str,
        test_file: bool = False,
    ) -> None:
        if platform.machine() != "x86_64" or ctypes.sizeof(ctypes.c_void_p) != 8:
            raise AwError("tid_carrier_bpf_architecture")
        status = _status(handoff)
        if (
            not _valid_uuid(registration_id)
            or status.get("registration_id") != registration_id
            or not _valid_id(aw_instance_id)
        ):
            raise AwError("tid_carrier_binding_mismatch")
        super().__init__()
        self._instance = aw_instance_id
        self._active: dict[threading.Thread, object] = {}
        self._lock = threading.Lock()
        self._region = map_region(fd, _STRIDE, sender_verified=test_file is not True)
        try:
            self._region.madvise(mmap.MADV_DONTFORK)
            self._base = ctypes.addressof(ctypes.c_char.from_buffer(self._region))
            check_atomics(self._base)
        except BaseException:
            self._region.close()
            raise

    @classmethod
    def from_deployment(cls, **options: Unpack[SightDeployment]) -> Self | None:
        """Open one trusted FD or connect once. Disabled workers skip discovery.

        Explicit settings override AW_SIGHT_CARRIER_* environment values.
        Set ENABLED=1 and PEER_UID for socket delivery. Supply the admitted
        Task or AW_INSTANCE_ID. INSTANCE_KEY and REGISTRATION_ID pin UUIDs.
        An inherited fd requires its handoff and a trusted registration ID.
        """
        if not sight_enabled(options):
            return None
        env = os.environ
        instance = options.get(
            "aw_instance_id", env.get("AW_SIGHT_CARRIER_AW_INSTANCE_ID")
        )
        if "task" in options:
            admitted = _task_binding(options["task"])["instance_id"]
            if instance is not None and instance != admitted:
                raise AwError("tid_carrier_binding_mismatch")
            instance = admitted
        registration = options.get(
            "registration_id", env.get("AW_SIGHT_CARRIER_REGISTRATION_ID")
        )
        key = options.get("instance_key", env.get("AW_SIGHT_CARRIER_INSTANCE_KEY"))
        if (
            not _valid_id(instance)
            or (registration is not None and not _valid_uuid(registration))
            or (key is not None and not _valid_uuid(key))
        ):
            raise AwError("tid_carrier_binding_mismatch")
        if "fd" in options or "handoff" in options:
            if (
                "fd" not in options
                or "handoff" not in options
                or registration is None
                or options.keys() & {"socket_path", "peer_uid", "timeout_ms"}
            ):
                raise AwError("tid_carrier_invalid_call")
            handoff = options["handoff"]
            assigned = _status(handoff).get("instance_key")
            if not _valid_uuid(assigned) or (key is not None and assigned != key):
                raise AwError("tid_carrier_binding_mismatch")
            return cls(
                options["fd"],
                handoff,
                registration_id=registration,
                aw_instance_id=instance,
            )
        return cls.connect(
            options.get("socket_path"),
            peer_uid=sight_peer_uid(options),
            aw_instance_id=instance,
            registration_id=registration,
            instance_key=key,
            timeout_ms=options.get("timeout_ms", 1000),
        )

    @classmethod
    def connect(
        cls,
        socket_path: str | None = None,
        *,
        peer_uid: int,
        aw_instance_id: str,
        registration_id: str | None = None,
        instance_key: str | None = None,
        timeout_ms: int = 1000,
    ) -> Self:
        """Receive a sender-verified map. Optional UUIDs pin a known assignment."""
        if socket_path is None:
            socket_path = os.environ.get(
                "AW_SIGHT_CARRIER_SOCKET", "/run/agent-sec-core/carrier.sock"
            )
        if (
            not _valid_id(socket_path)
            or not socket_path.startswith("/")
            or type(peer_uid) is not int
            or not 0 <= peer_uid < 2**32 - 1
            or type(timeout_ms) is not int
            or not 1 <= timeout_ms <= 60_000
        ):
            raise AwError("tid_carrier_invalid_call")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
                peer.settimeout(timeout_ms / 1000)
                peer.connect(socket_path)
                creds = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                if struct.unpack("=iII", creds)[1] != peer_uid:
                    raise AwError("tid_carrier_binding_mismatch")
                with _receive_map(peer) as (fd, handoff):
                    status = _status(handoff)
                    registration = status.get("registration_id")
                    key = status.get("instance_key")
                    if (
                        not _valid_uuid(key)
                        or (instance_key is not None and key != instance_key)
                        or (
                            registration_id is not None
                            and registration != registration_id
                        )
                    ):
                        raise AwError("tid_carrier_binding_mismatch")
                    writer = cls(
                        fd,
                        handoff,
                        registration_id=registration,
                        aw_instance_id=aw_instance_id,
                    )
                    try:
                        ack = dict(registration_id=registration, carrier_abi=3)
                        packet = json.dumps(ack).encode()
                        peer.setblocking(False)
                        if peer.send(packet) != len(packet):
                            raise AwError("tid_carrier_handoff_failed")
                    except BaseException:
                        writer.close()
                        raise
                    return writer
        except OSError:
            raise AwError("tid_carrier_handoff_failed") from None

    def _check_process(self) -> None:
        if self._pid != os.getpid():
            raise AwError("tid_carrier_forked")

    def close(self) -> None:
        """Release this mapping after all synchronous operations finish."""
        self._check_process()
        with self._lock:
            if self._active:
                raise AwError("tid_carrier_busy")
            self._region.close()

    def run_tool_sync(
        self,
        task: Task,
        session_key: str,
        function: Callable,
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Publish the trusted key only during the synchronous tool call."""
        self._check_tool(function)
        scope = _TaskScope(task)
        marker = SessionKeyIdentity(scope.identity["instance_id"], session_key)
        return self._run(self._publish_sync, marker, scope, function, *args, **kwargs)

    def _publish_sync(self, identity: SessionKeyIdentity | None) -> bool:
        return self._publish(identity, stack=True)

    def __call__(self, identity: SessionKeyIdentity | None) -> bool:
        """Publish or clear a key for a host that owns the restore stack."""
        return self._publish(identity, stack=False)

    def _publish(self, identity: SessionKeyIdentity | None, *, stack: object) -> bool:
        self._check_process()
        if identity is None:
            payload = bytes(48)
        else:
            if (
                not isinstance(identity, SessionKeyIdentity)
                or identity.instance_id != self._instance
            ):
                raise AwError("tid_carrier_binding_mismatch")
            payload = struct.pack("=32sIIQ", _digest(identity.session_key), 1, 1, 0)

        thread = threading.current_thread()
        tid = threading.get_native_id()
        offset = tid % SLOTS * _STRIDE
        sequence = self._base + offset
        owner = sequence + 8
        local = (self._pid << 32) | tid
        with self._lock:
            if self._region.closed:
                raise AwError("tid_carrier_closed")
            active = thread in self._active
            if active:
                # Two independent restore stacks cannot share an active marker.
                if self._active[thread] is not stack or load(owner, 2) != local:
                    raise AwError("tid_carrier_slot_collision")
            elif (
                identity is None
                or load(sequence + 48, 2) >> 32
                or not claim(owner, local)
            ):
                raise AwError("tid_carrier_slot_collision")
            # Never make an interrupted write look complete or wrap to zero.
            version = load(sequence, 2)
            if version % 2 or version >= 2**64 - (2 if identity is None else 4):
                if not active:
                    store(owner, 0, 3)
                raise AwError("tid_carrier_invalid_sequence")
            self._active[thread] = stack
            advance(sequence, 1, 4)  # acquire-release
            self._region[offset + 16 : offset + _STRIDE] = payload
            advance(sequence, 1, 3)  # release
            if identity is None:
                store(owner, 0, 3)
                del self._active[thread]
        return True


class SightSessionCarrier(ThreadExecution):
    """Share one v3 writer across the executing worker's tool steps."""

    _await_steps = AdmittedSteps

    def __init__(self) -> None:
        super().__init__()
        self._writer: SightSessionWriter | None = None
        self._pending = 0
        self._closed = False
        self._failed = False

    @classmethod
    def from_deployment(cls, **options: Unpack[SightDeployment]) -> Self | None:
        """Create a carrier only when the deployment selects Sight."""
        writer = SightSessionWriter.from_deployment(**options)
        if writer is None:
            return None
        carrier = cls()
        carrier.attach(writer)
        return carrier

    def bind_session(self, task: Task, session_key: str) -> "SightSessionBinding":
        """Pin the original key and Scope without publishing on the caller."""
        self._check()
        scope = _TaskScope(task)
        _digest(session_key)
        if (
            self._writer is None
            or self._writer._instance != scope.identity["instance_id"]
        ):
            raise AwError("tid_carrier_binding_mismatch")
        return SightSessionBinding(self, scope, session_key)

    def attach(self, writer: SightSessionWriter) -> None:
        """Accept a writer once the host knows the admitted AW instance."""
        self._check()
        with self._lock:
            self._check()
            if self._writer is not None or not isinstance(writer, SightSessionWriter):
                raise AwError("tid_carrier_invalid_writer")
            self._writer = writer

    def _check(self) -> None:
        self._check_process()
        if self._closed:
            raise AwError("tid_carrier_closed")
        if self._failed:
            raise AwError("tid_carrier_publication_failed")

    def _close_slot(self, slot: Any) -> int:
        # Retired SDK tasks unwind without publishing the revoked key.
        return 0

    def _publish(self, marker: SessionKeyIdentity | None) -> None:
        if self._writer is None:
            raise AwError("tid_carrier_invalid_writer")
        if self._writer._publish(marker, stack=self) is not True:
            raise AwError("tid_carrier_publication_failed")

    def _checked_marker(self, slot: Any) -> SessionKeyIdentity:
        self._streams.check()
        return slot.marker()

    @contextmanager
    def _scope(
        self, slot: Any, marker: SessionKeyIdentity | None = None
    ) -> Iterator[None]:
        self._check()
        previous = getattr(self._local, "slot", None)
        previous_cleanup = getattr(self._local, "cleanup", False)
        previous_marker = getattr(self._local, "marker", None)
        with self._lock:
            self._check()
            cleanup = marker is not None
            if slot and marker is None:
                marker = self._checked_marker(slot)
            if marker or previous_marker:
                self._publish(marker)
            # Child tasks and callbacks always revalidate the original tool.
            self._local.slot = slot
            self._local.marker = marker
            self._local.cleanup = cleanup
            self._active += 1
        try:
            yield
        finally:
            self._check_process()
            with self._lock:
                # A nested operation can retire the enclosing session.
                if previous_marker and not previous_cleanup:
                    try:
                        self._checked_marker(previous)
                    except AwError:
                        previous_marker = None
                marked = self._local.marker is not None
                self._local.slot = previous
                self._local.marker = previous_marker
                self._local.cleanup = previous_cleanup
                self._active -= 1
                if previous_marker or marked:
                    try:
                        self._publish(previous_marker)
                    except BaseException:
                        # The worker is unsafe for further dispatch after a lost restore.
                        self._failed = True
                        if marked:
                            self._publish(None)
                        raise

    def capture(self, callback: Callable) -> Callable:
        """Bind a synchronous callback for call_soon or a direct pool submission."""
        self._check()
        slot = getattr(self._local, "slot", None)
        if not slot or _async_tool(callback):
            raise AwError("tid_carrier_unsupported_tool")
        owners = self._streams.owners.get()

        def run(*args: Any, **kwargs: Any) -> Any:
            with self._streams.activate(owners), self._bound(slot)():
                with self._scope(slot):
                    return _eager(callback(*args, **kwargs))

        return run

    def _check_process(self) -> None:
        if os.getpid() != self._tgid:
            raise AwError("tid_carrier_forked")

    def close(self) -> None:
        """Release the writer after the host drains submitted work."""
        self._check_process()
        with self._lock:
            if self._closed:
                return
            if self._pending:
                raise AwError("tid_carrier_busy")
            self._uninstall()
            if self._writer is not None:
                self._writer.close()
            self._closed = True


class SightSessionBinding:
    """Dispatch only while this binding and the original Task remain live."""

    def __init__(
        self, carrier: SightSessionCarrier, scope: _TaskScope, key: str
    ) -> None:
        self._carrier = carrier
        self._scope = scope
        self._marker = SessionKeyIdentity(scope.identity["instance_id"], key)

    def marker(self) -> SessionKeyIdentity:
        self._scope.check()
        return self._marker

    def close(self) -> None:
        """Revoke queued operations and callbacks without closing the shared writer."""
        with self._carrier._lock:
            self._scope.active = False

    def run_sync(self, operation: Callable, /, *args: Any, **kwargs: Any) -> Any:
        """Run a synchronous leaf on the calling thread."""
        if _async_tool(operation):
            raise AwError("tid_carrier_unsupported_tool")
        with self._carrier._scope(self):
            return _eager(operation(*args, **kwargs))

    async def run(self, operation: Callable, /, *args: Any, **kwargs: Any) -> Any:
        """Drive an async tool, including its child Tasks and asyncio pool jobs."""
        if not _async_tool(operation):
            return self.run_sync(operation, *args, **kwargs)
        self._carrier._checked_marker(self)
        self._carrier.install_executor()
        with self._carrier._lock:
            self._carrier._check()
            self._carrier._pending += 1
        try:
            return _eager(await self._carrier._await(self, operation, *args, **kwargs))
        finally:
            with self._carrier._lock:
                self._carrier._pending -= 1
