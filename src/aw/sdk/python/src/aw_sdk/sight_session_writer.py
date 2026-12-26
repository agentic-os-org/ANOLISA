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
from typing import Any, NamedTuple
from uuid import UUID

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
from aw_sdk.session_carrier import _SyncPublication, _task_binding
from aw_sdk.transport import AwError

_STRIDE = 64


class SessionKeyIdentity(NamedTuple):
    """The admitted AW instance and the original session key."""

    instance_id: str
    session_key: str


def _digest(text: str) -> bytes:
    if (
        not isinstance(text, str)
        or not text.strip()
        or any(unicodedata.category(c) in ("Cc", "Cs") for c in text)
    ):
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
            or not isinstance(aw_instance_id, str)
            or not aw_instance_id.strip()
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
    def connect(
        cls,
        socket_path: str | None = None,
        *,
        peer_uid: int,
        aw_instance_id: str,
        registration_id: str | None = None,
        instance_key: str | None = None,
        timeout_ms: int = 1000,
    ) -> "SightSessionWriter":
        """Receive a sender-verified map. Optional UUIDs pin a known assignment."""
        if socket_path is None:
            socket_path = os.environ.get(
                "AW_SIGHT_CARRIER_SOCKET", "/run/agent-sec-core/carrier.sock"
            )
        if (
            not isinstance(socket_path, str)
            or not socket_path.startswith("/")
            or "\0" in socket_path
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
        marker = SessionKeyIdentity(_task_binding(task)["instance_id"], session_key)
        return self._run(self._publish_sync, marker, function, *args, **kwargs)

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
