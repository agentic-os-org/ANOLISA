"""Shared service lifecycle and framed RPC for SDK contract tests."""

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time

FIXTURE = json.loads((Path(__file__).parent / "fixtures/contract.json").read_text())


def owner() -> dict:
    ticks = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
    return {"pid": os.getpid(), "start_ticks": ticks}


def exchange(
    endpoint: Path, identity: dict | None, operation: dict, *, timeout: float = 5.0
) -> dict:
    bounded = min(5.0, max(0.05, timeout))
    deadline = time.monotonic_ns() + int(bounded * 1_000_000_000)
    request = json.dumps({
        "api_version": FIXTURE["service_protocol"],
        "identity": identity,
        "deadline_ns": deadline,
        "operation": operation,
    }).encode()
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(bounded)
        connection.connect(str(endpoint))
        credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        _, uid, _ = struct.unpack("3i", credentials)
        assert uid == os.getuid()
        connection.sendall(struct.pack("!I", len(request)) + request)

        def receive(size: int) -> bytearray:
            data = bytearray()
            while len(data) < size:
                piece = connection.recv(size - len(data))
                if not piece:
                    raise EOFError("incomplete RPC response")
                data.extend(piece)
            return data

        (length,) = struct.unpack("!I", receive(4))
        assert length <= 9 * 1024 * 1024
        response = json.loads(receive(length))
        assert time.monotonic_ns() < deadline
        assert response["api_version"] == FIXTURE["service_protocol"]
        if identity is not None:
            assert response["identity"] == identity
        return response


@contextmanager
def serve(
    binary: str,
    path: Path,
    config: dict,
    endpoint: Path,
    log_path: Path,
    *,
    startup_timeout: int = 10,
    stop_timeout: int = 5,
) -> Iterator[subprocess.Popen]:
    """Wait for status readiness on this test's socket and reap the service on exit."""
    path.write_text(json.dumps(config))
    with log_path.open("wb") as log:
        child = subprocess.Popen(
            [binary, "service", "serve", "--config", str(path), "--state-dir", str(endpoint.parent)],
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + startup_timeout
            while True:
                remaining = deadline - time.monotonic()
                if child.poll() is not None or remaining <= 0:
                    raise RuntimeError(log_path.read_text())
                if endpoint.exists():
                    try:
                        status = exchange(endpoint, None, {"method": "status"}, timeout=remaining)
                        if status.get("error") is not None:
                            raise RuntimeError(f"AW status failed: {status['error']}")
                        break
                    except (OSError, EOFError):
                        pass
                time.sleep(0.01)
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=stop_timeout)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def policy_config(
    name: str,
    state: Path,
    provider: Path,
    settings: dict,
    events: dict,
    *,
    budget_ms: int = 3000,
    timeout_ms: int = 2000,
) -> dict:
    return {
        "apiVersion": "aw/v1alpha1",
        "kind": "AWConfiguration",
        "metadata": {"name": name},
        "spec": {
            "daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(state)},
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": budget_ms},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "agents": {"app": {"adapter": "sdk", "argv": ["/bin/true"]}},
            "providers": {
                "policy": {
                    "protocol": "aw-provider/v1alpha2",
                    "transport": {
                        "type": "stdio",
                        "location": "agent",
                        "argv": [sys.executable, str(provider)],
                    },
                    "timeout_ms": timeout_ms,
                    "max_output_bytes": 4096,
                    "config": settings,
                }
            },
            "events": events,
        },
    }


def policy_event(*steps: str, observe: bool = False) -> dict:
    return {
        "enabled": True,
        "required": True,
        "steps": [
            {
                "id": name,
                "provider": "policy",
                "operation": "record" if observe else "check",
                "effects": ["observe"] if observe else ["observe", "block"],
                "on_error": "report" if observe else "block",
            }
            for name in steps
        ],
    }
