"""Bounded, once-only local RPC with authenticated Linux peers."""

import asyncio
import errno
import json
import os
from pathlib import Path
import socket
import stat
import struct
import time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from aw_sdk.client import Instance

SERVICE = "aw-service/v1alpha7"
SDK = "aw-sdk/v1"
MAX_FRAME = 9 * 1024 * 1024
UNAVAILABLE = {errno.ENOENT, errno.ECONNREFUSED, errno.ECONNRESET, errno.EPIPE, errno.ETIMEDOUT}


class AwError(RuntimeError):
    """A protocol/policy error, distinct from locally observed transport loss."""

    def __init__(
        self, code: str, *, unavailable: bool = False, request_sent: bool = False
    ) -> None:
        super().__init__(code)
        self.code = code
        self.unavailable = unavailable
        self.request_sent = request_sent


def same_identity(left: dict | None, right: dict | None) -> bool:
    return bool(left and right and left == right)


def callback_command(instance_id: str, hook: dict, payload: dict, *, close: bool) -> dict:
    """Use the same event identity for dispatch and interrupted step cleanup."""
    return {
        "method": "sdk_callback",
        "instance_id": instance_id,
        "event": hook["event"],
        "step_id": hook["step"],
        "native_input": payload,
        "close": close,
    }


def register_sdk_command(instance: "Instance") -> dict:
    """Build a new registration and the owner key used to recover its response."""
    ticks = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
    return {
        "action": "register_sdk",
        "sdk_version": SDK,
        "availability": instance.availability,
        **({"scope_reload": True} if instance.reloadable else {}),
        "key": {"request_id": str(uuid4()), "owner": {"pid": os.getpid(), "start_ticks": ticks}},
        "target": instance.target,
        "capabilities": instance.capabilities,
        **({"tool_sources": instance.tool_sources} if instance.tool_sources is not None else {}),
        "cwd": instance.cwd,
        "environment": instance.environment,
        **({"profile_digests": instance.profile_digests} if instance.profile_digests else {}),
        **({"callback_windows": instance.callback_windows} if instance.callback_windows else {}),
        **({"config": instance.config} if instance.config is not None else {}),
    }


async def rpc(
    endpoint: str, identity: dict | None, operation: dict, timeout_ms: int
) -> dict[str, Any]:
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 60000:
        raise AwError("invalid_timeout")
    path = Path(endpoint)
    if not path.is_absolute():
        raise AwError("endpoint_must_be_absolute")
    request_sent = False
    writer = None
    deadline = time.monotonic_ns() + timeout_ms * 1_000_000
    try:
        async with asyncio.timeout(timeout_ms / 1000) as budget:
            parent = path.parent.lstat()
            metadata = path.lstat()
            if (
                not stat.S_ISDIR(parent.st_mode)
                or parent.st_uid != os.geteuid()
                or parent.st_mode & 0o077
                or not stat.S_ISSOCK(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or metadata.st_mode & 0o077
            ):
                raise AwError("endpoint_identity")
            reader, writer = await asyncio.open_unix_connection(endpoint, limit=MAX_FRAME + 4)
            peer = writer.get_extra_info("socket").getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, 12
            )
            if struct.unpack("3i", peer)[1] != os.geteuid():
                raise AwError("endpoint_identity")
            request = json.dumps(
                {
                    "api_version": SERVICE,
                    "identity": identity,
                    "deadline_ns": deadline,
                    "operation": operation,
                },
                allow_nan=False,
            ).encode()
            if len(request) > MAX_FRAME:
                raise AwError("frame_limit")
            writer.write(struct.pack("!I", len(request)) + request)
            request_sent = True
            await writer.drain()
            (length,) = struct.unpack("!I", await reader.readexactly(4))
            if not 0 < length <= MAX_FRAME:
                raise AwError("frame_limit")
            try:
                response = json.loads(await reader.readexactly(length))
            except (ValueError, UnicodeError) as error:
                raise AwError("invalid_response") from error
            if not isinstance(response, dict) or response.get("api_version") != SERVICE:
                raise AwError("protocol_version")
            received = response.get("identity")
            if not isinstance(received, dict) or not all(
                received.get(key) for key in ("generation", "config_revision")
            ):
                raise AwError("invalid_response")
            if identity is not None and not same_identity(identity, received):
                if (
                    operation.get("method") in ("release_instance", "approval_next")
                    or operation.get("close") is True
                ):
                    raise AwError("stale_service")
                raise AwError("ECONNRESET", unavailable=True)
            remote_error = response.get("error")
            if remote_error is not None:
                if not isinstance(remote_error, str) or response.get("result") is not None:
                    raise AwError("invalid_response")
            elif not isinstance(response.get("result"), dict):
                raise AwError("invalid_response")
            elif time.monotonic_ns() >= deadline:
                raise TimeoutError
        # The peer releases its connection slot before closing its end.
        try:
            async with asyncio.timeout_at(budget.when()):
                writer.write_eof()
                if await reader.read(1):
                    raise AwError("invalid_frame")
        except OSError:
            # A timeout or socket error during teardown preserves the validated reply.
            pass
        if remote_error is not None:
            raise AwError(remote_error)
        return response
    except TimeoutError as error:
        raise AwError("ETIMEDOUT", unavailable=True, request_sent=request_sent) from error
    except asyncio.IncompleteReadError as error:
        raise AwError("ECONNRESET", unavailable=True, request_sent=request_sent) from error
    except OSError as error:
        raise AwError(
            errno.errorcode.get(error.errno, "transport_error"),
            unavailable=error.errno in UNAVAILABLE,
            request_sent=request_sent,
        ) from error
    finally:
        if writer is not None:
            # No further payload is written, and cancellation never waits on the peer.
            writer.close()
