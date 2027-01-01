"""Publish full dispatch identities in a delegated Linux thread table."""

import ctypes
import mmap
import os
import struct
import threading

from aw_sdk._tid_map import SLOTS, advance, check_atomics, claim, map_region, store
from aw_sdk.transport import AwError


class SessionWriter:
    """Borrow a per-process FD and publish on the calling thread."""

    def __init__(self, fd: int) -> None:
        self._pid = os.getpid()
        self._active: set[threading.Thread] = set()
        self._lock = threading.Lock()
        self._region = map_region(fd, 1024)
        try:
            self._region.madvise(mmap.MADV_DONTFORK)
            self._base = ctypes.addressof(ctypes.c_char.from_buffer(self._region))
            check_atomics(self._base)
        except BaseException:
            self._region.close()
            raise

    def _check_process(self) -> None:
        if self._pid != os.getpid():
            raise AwError("tid_carrier_forked")

    def close(self) -> None:
        """Release the mapping after all marked operations finish."""
        self._check_process()
        with self._lock:
            if self._active:
                raise AwError("tid_carrier_busy")
            self._region.close()

    def __call__(self, identity: tuple[str, str, str] | None) -> bool:
        """Set, restore or clear this thread's marker."""
        self._check_process()
        if identity is None:
            payload = bytes(1008)
        else:
            if not isinstance(identity, tuple) or len(identity) != 3:
                raise AwError("tid_carrier_binding_mismatch")
            fields = []
            for text, limit in zip(identity, (256, 512, 240)):
                if (
                    not isinstance(text, str)
                    or not text.replace("\ufeff", "").strip()
                    or "\0" in text
                ):
                    raise AwError("tid_carrier_binding_mismatch")
                try:
                    raw = text.encode("utf-8")
                except UnicodeEncodeError as error:
                    raise AwError("tid_carrier_binding_mismatch") from error
                if len(raw) > limit:
                    raise AwError("tid_carrier_binding_mismatch")
                fields.append(raw)
            payload = struct.pack("256s512s240s", *fields)

        thread = threading.current_thread()
        tid = threading.get_native_id()
        offset = tid % SLOTS * 1024
        owner = self._base + offset
        with self._lock:
            if self._region.closed:
                raise AwError("tid_carrier_closed")
            if thread not in self._active:
                if identity is None or not claim(owner, (self._pid << 32) | tid):
                    raise AwError("tid_carrier_slot_collision")
                self._active.add(thread)
            # Only the owning thread writes. Odd sequences indicate a partial copy.
            advance(owner + 8, 1, 4)  # acquire-release
            self._region[offset + 16 : offset + 1024] = payload
            advance(owner + 8, 1, 3)  # release
            if identity is None:
                store(owner, 0, 3)
                self._active.remove(thread)
        return True
