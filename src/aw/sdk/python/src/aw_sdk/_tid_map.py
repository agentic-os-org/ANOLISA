"""Linux memory and atomic operations for tid_session_abi.h (native endian)."""

import ctypes as C
import fcntl
import mmap
import os
import platform
import stat
import struct

from aw_sdk.transport import AwError

AW_TID_ABI_VERSION = 1
SLOTS = 1024
STRIDE = 16
AW_ROLE_HARNESS = 0
AW_ROLE_AGENT_TOOL = 1
SIZE = SLOTS * STRIDE

# An ordinary Python or ctypes assignment has no cross-CPU release guarantee.
try:
    _atomic = C.PyDLL("libatomic.so.1")
    store = getattr(_atomic, "__atomic_store_8")
    store.argtypes = [C.c_void_p, C.c_uint64, C.c_int]
    store.restype = None
    load = getattr(_atomic, "__atomic_load_8")
    load.argtypes = [C.c_void_p, C.c_int]
    load.restype = C.c_uint64
    advance = getattr(_atomic, "__atomic_fetch_add_8")
    advance.argtypes = store.argtypes
    advance.restype = C.c_uint64
    _cas = getattr(_atomic, "__atomic_compare_exchange_8")
    _cas.argtypes = [
        C.c_void_p,
        C.POINTER(C.c_uint64),
        C.c_uint64,
        C.c_bool,
        C.c_int,
        C.c_int,
    ]
    _cas.restype = C.c_bool
    _lock_free = getattr(_atomic, "__atomic_is_lock_free")
    _lock_free.argtypes = [C.c_size_t, C.c_void_p]
    _lock_free.restype = C.c_bool
except (OSError, AttributeError) as error:
    raise AwError("tid_carrier_atomics_unavailable") from error


def check_atomics(address: int) -> None:
    if address % 8 or not _lock_free(8, address):
        raise AwError("tid_carrier_atomics_unavailable")


def claim(address: int, owner: int) -> bool:
    return _cas(address, C.byref(C.c_uint64(0)), owner, False, 4, 2)


def open_private(path: str, flags: int) -> int:
    if not os.path.isabs(path):
        raise AwError("tid_carrier_path_must_be_absolute")
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise AwError("tid_carrier_private_file_required")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _bpf(command: int, attr: bytes) -> int:
    number = {"x86_64": 321, "aarch64": 280}.get(platform.machine())
    if number is None or C.sizeof(C.c_void_p) != 8:
        raise AwError("tid_carrier_bpf_architecture")
    syscall = C.CDLL(None, use_errno=True).syscall
    syscall.restype = C.c_long
    result = syscall(number, command, C.c_char_p(attr), len(attr))
    if result < 0:
        error = C.get_errno()
        raise OSError(error, os.strerror(error))
    return result


def open_pin(path: str) -> int:
    raw = os.fsencode(path)
    if not os.path.isabs(raw) or b"\0" in raw:
        raise AwError("tid_carrier_invalid_pin")
    name = C.create_string_buffer(raw)
    return _bpf(7, struct.pack("=QII", C.addressof(name), 0, 0))  # BPF_OBJ_GET


def check_map(fd: int, stride: int = STRIDE) -> None:
    # The launcher can delegate mmap access to a worker without bpf(2).
    try:
        with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as source:
            fields = dict(line.split(":", 1) for line in source)
        kind = int(fields["map_type"])
        key_size = int(fields["key_size"])
        value_size = int(fields["value_size"])
        entries = int(fields["max_entries"])
        flags = int(fields["map_flags"], 16)
    except OSError:
        info = (C.c_uint32 * 6)()
        _bpf(15, struct.pack("=IIQ", fd, C.sizeof(info), C.addressof(info)))
        kind, _, key_size, value_size, entries, flags = info
    except (KeyError, ValueError) as error:
        raise AwError("tid_carrier_invalid_map") from error
    if (kind, key_size, value_size, entries) != (2, 4, stride, SLOTS) or not flags & (
        1 << 10
    ):
        raise AwError("tid_carrier_invalid_map")


def map_region(
    fd: int, stride: int = STRIDE, *, launcher_verified: bool = False
) -> mmap.mmap:
    """Validate and map the same open file, even if the caller reuses its FD."""
    if type(fd) is not int or not 0 <= fd < 2**31:
        raise AwError("tid_carrier_invalid_fd")
    size = stride * SLOTS
    owned = os.dup(fd)
    try:
        if fcntl.fcntl(owned, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDWR:
            raise AwError("tid_carrier_invalid_map")
        info = os.fstat(owned)
        if launcher_verified:
            # A BPF array uses an anonymous inode. The launcher must verify
            # its ID and shape before delegation to a worker without fdinfo.
            if stat.S_IFMT(info.st_mode):
                raise AwError("tid_carrier_invalid_map")
        elif stat.S_ISREG(info.st_mode):
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise AwError("tid_carrier_private_file_required")
            if info.st_size != size:
                raise AwError("tid_carrier_invalid_size")
        else:
            check_map(owned, stride)
        return mmap.mmap(
            owned, size, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE
        )
    finally:
        os.close(owned)
