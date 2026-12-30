"""Input validation for the single-run benchmark CLI helpers."""

from __future__ import annotations

import ipaddress
import string
import unicodedata

MAX_PORT = 65535
HOST_CHARACTERS = set(string.ascii_letters + string.digits + ".-_:%")


def _fail(message: str) -> None:
    raise SystemExit(message)


def _is_ipv6(value: str) -> bool:
    try:
        ipaddress.IPv6Address(value)
    except ValueError:
        return False
    return True


def validate_host(
    value: str, *, option: str = "--host", allow_ipv6: bool = True
) -> str:
    """Return *value* when it is a bare ASCII host name or IP address.

    With ``allow_ipv6=False`` bare IPv6 literals are rejected because the
    caller binds an IPv4-only socket.
    """
    if not isinstance(value, str):
        _fail(f"{option} must be a host name, got {type(value).__name__}")
    if not value.strip() or value != value.strip():
        _fail(f"{option} must be a non-empty host without surrounding whitespace")
    for char in value:
        if char.isspace() or unicodedata.category(char) == "Cc":
            _fail(f"{option} must not contain whitespace or control characters")
        if char not in HOST_CHARACTERS:
            _fail(f"{option} must be a bare ASCII host name or IP address, got {value}")
    if ":" in value and not _is_ipv6(value):
        _fail(f"{option} must not include a port; pass --port separately, got {value}")
    if not allow_ipv6 and _is_ipv6(value):
        _fail(f"{option} must be an IPv4 host name or address, got {value}")
    return value


def validate_port(value: int, *, option: str = "--port") -> int:
    """Return *value* when it is a usable TCP port number."""
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(f"{option} must be an integer TCP port, got {value!r}")
    if not 1 <= value <= MAX_PORT:
        _fail(f"{option} must be between 1 and {MAX_PORT}, got {value}")
    return value


def validate_process_id(value: int, *, option: str = "--watch-pid") -> int:
    """Return *value* when it is a positive process id; liveness is checked later."""
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(f"{option} must be an integer process id, got {value!r}")
    if value < 1:
        _fail(f"{option} must be a positive process id, got {value}")
    return value
