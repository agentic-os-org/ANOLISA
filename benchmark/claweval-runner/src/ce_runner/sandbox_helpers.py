# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Fixed-port sandbox container lifecycle for per-trial isolation.

Each trial gets a fresh container bound to a KNOWN host port so that:
- The MCP sandbox URL registered in the gateway config remains stable.
- File-system state injected by a prior trial cannot leak.
- env_snapshot collection is always from a clean container.

Usage (inside _execute_one):
    handle = start_sandbox_container(image, run_id, host_port)
    try:
        ...  # inject files, run agent, collect snapshot
    finally:
        stop_sandbox_container(handle)
"""

from __future__ import annotations

import hashlib
import math
import re
import time
import unicodedata
from typing import Any

import httpx

from ._common import log

DEFAULT_SANDBOX_IMAGE = "claw-eval-agent:latest"
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _validate_run_id(run_id: object) -> str:
    if not isinstance(run_id, str):
        raise ValueError(f"run_id must be a non-empty string, got {type(run_id).__name__}")
    if any(unicodedata.category(ch) == "Cc" for ch in run_id):
        raise ValueError(f"Invalid run_id {run_id!r}: control characters are not allowed")
    if not run_id.strip():
        raise ValueError("run_id must not be blank")
    if not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"Invalid run_id {run_id!r}: only [A-Za-z0-9_.-] characters are allowed")
    return run_id


def sandbox_run_id(task_id: object, *, prefix: str = "", suffix: str = "") -> str:
    """Return a Docker-safe run_id derived from a task ID.

    Docker rejects container names outside ``[A-Za-z0-9_.-]`` while task IDs
    may contain spaces, punctuation, or non-ASCII text. Safe task IDs keep
    their existing readable run_id; other task IDs are folded to an ASCII
    fragment plus a stable hash so distinct IDs stay distinct.
    """
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id must be a non-empty string")
    if any(unicodedata.category(ch) == "Cc" for ch in task_id):
        raise ValueError(f"Invalid task_id {task_id!r}: control characters are not allowed")
    if not isinstance(prefix, str) or not isinstance(suffix, str):
        raise ValueError("run_id prefix and suffix must be strings")
    if _RUN_ID_RE.fullmatch(task_id):
        task_part = task_id
    else:
        readable = re.sub(r"[^A-Za-z0-9_.-]+", "-", task_id).strip("-._")
        readable = readable[:48].rstrip("-._") or "task"
        digest = hashlib.sha256(
            task_id.encode("utf-8", errors="surrogatepass")
        ).hexdigest()[:16]
        task_part = f"{readable}-{digest}"
    return _validate_run_id(f"{prefix}{task_part}{suffix}")


def _validate_port(port: object, *, label: str) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError(f"{label} must be an integer between 1 and 65535, got {port!r}")
    return port


def _validate_mem_limit(mem_limit: object) -> str | int:
    if isinstance(mem_limit, bool):
        raise ValueError(f"mem_limit must be a positive integer or non-blank string, got {mem_limit!r}")
    if isinstance(mem_limit, int):
        if mem_limit <= 0:
            raise ValueError(f"mem_limit must be positive, got {mem_limit!r}")
        return mem_limit
    if not isinstance(mem_limit, str):
        raise ValueError(f"mem_limit must be a positive integer or non-blank string, got {type(mem_limit).__name__}")
    if any(unicodedata.category(ch) == "Cc" for ch in mem_limit):
        raise ValueError(f"Invalid mem_limit {mem_limit!r}: control characters are not allowed")
    if not mem_limit.strip():
        raise ValueError("mem_limit must not be blank")
    if any(ch.isspace() for ch in mem_limit):
        raise ValueError(f"Invalid mem_limit {mem_limit!r}: whitespace is not allowed")
    return mem_limit


def _validate_cpu_limit(cpu_limit: object) -> int:
    if isinstance(cpu_limit, bool) or not isinstance(cpu_limit, (int, float)):
        raise ValueError(f"cpu_limit must be a positive finite number, got {cpu_limit!r}")
    if not math.isfinite(cpu_limit) or cpu_limit <= 0:
        raise ValueError(f"cpu_limit must be a positive finite number, got {cpu_limit!r}")
    scaled = cpu_limit * 1e9
    if not math.isfinite(scaled):
        raise ValueError(f"cpu_limit overflows Docker nano_cpus: {cpu_limit!r}")
    nano_cpus = int(scaled)
    if nano_cpus < 1:
        raise ValueError(f"cpu_limit is too small for Docker nano_cpus: {cpu_limit!r}")
    return nano_cpus


def validate_sandbox_image(image: object) -> str:
    """Validate an explicit Docker sandbox image reference.

    Rejects non-strings, blank values, Unicode ``Cc`` control characters
    (C0/DEL/C1), any whitespace, and leading ``-`` so invalid image names
    fail before dry-run acceptance, config mutation, or Docker startup.
    """
    if not isinstance(image, str):
        raise ValueError(
            f"sandbox image must be a non-empty string, got {type(image).__name__}"
        )
    if not image:
        raise ValueError("sandbox image must not be blank")
    if any(unicodedata.category(ch) == "Cc" for ch in image):
        raise ValueError(
            f"Invalid sandbox image {image!r}: control characters are not allowed"
        )
    if not image.strip():
        raise ValueError("sandbox image must not be blank")
    if any(ch.isspace() for ch in image):
        raise ValueError(
            f"Invalid sandbox image {image!r}: whitespace is not allowed"
        )
    if image.startswith("-"):
        raise ValueError(
            f"Invalid sandbox image {image!r}: must not start with '-'"
        )
    return image


def resolve_sandbox_image(image: object = None) -> str:
    """Return the validated Docker image name, or :data:`DEFAULT_SANDBOX_IMAGE` if omitted."""
    if image is None:
        return DEFAULT_SANDBOX_IMAGE
    return validate_sandbox_image(image)


def _close_docker_client(client: Any, run_id: str) -> None:
    close = getattr(client, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception as error:
        log(f"  [WARNING] close_docker_client({run_id}): {error}")


def _resolve_handle_client(handle: Any) -> Any:
    handle_dict = getattr(handle, "__dict__", None)
    if isinstance(handle_dict, dict) and "_docker_client" in handle_dict:
        return handle_dict["_docker_client"]
    container_client = getattr(handle.container, "client", None)
    if container_client is not None:
        return container_client
    return getattr(handle, "client", None)


def start_sandbox_container(
    image: str,
    run_id: str,
    host_port: int,
    sandbox_port: int = 8080,
    mem_limit: str | int = "2g",
    cpu_limit: float = 2.0,
):
    """Start sandbox container bound to a KNOWN host port.

    Returns a ContainerHandle (from claw_eval.runner.sandbox_runner).
    """
    image = validate_sandbox_image(image)
    run_id = _validate_run_id(run_id)
    host_port = _validate_port(host_port, label="host_port")
    sandbox_port = _validate_port(sandbox_port, label="sandbox_port")
    mem_limit = _validate_mem_limit(mem_limit)
    nano_cpus = _validate_cpu_limit(cpu_limit)
    from claw_eval.runner.sandbox_runner import ContainerHandle

    import docker

    client = docker.from_env()
    try:
        container = client.containers.run(
            image=image,
            detach=True,
            name=f"claw-agent-{run_id}",
            mem_limit=mem_limit,
            nano_cpus=nano_cpus,
            ports={f"{sandbox_port}/tcp": host_port},  # FIXED port
            labels={"app": "claw-eval", "role": "agent", "run_id": run_id},
        )
    except BaseException:
        try:
            _close_docker_client(client, run_id)
        except BaseException as error:
            log(f"  [WARNING] startup cleanup({run_id}): {error}")
        raise
    sandbox_url = f"http://localhost:{host_port}"
    try:
        _wait_healthy(f"{sandbox_url}/health")
        _probe_exec(sandbox_url)
        log(f"  [sandbox] container {run_id} ready on :{host_port}")
        handle = ContainerHandle(
            container=container,
            host_port=host_port,
            run_id=run_id,
            sandbox_url=sandbox_url,
        )
        if (
            callable(getattr(client, "close", None))
            and getattr(container, "client", None) is not client
        ):
            try:
                setattr(handle, "_docker_client", client)
            except (AttributeError, TypeError):
                pass
        return handle
    except BaseException:
        # The caller cannot release a container until its handle is returned.
        try:
            _release_container(container, run_id, client=client)
        except BaseException as error:
            log(f"  [WARNING] startup cleanup({run_id}): {error}")
        raise


def _release_container(
    container: Any,
    run_id: str,
    client: Any = None,
) -> None:
    resolved_client = (
        client if client is not None else getattr(container, "client", None)
    )
    errors: list[tuple[str, BaseException]] = []
    removed = False
    pending_base_error: BaseException | None = None
    try:
        for name, action in (
            ("stop", lambda: container.stop(timeout=10)),
            ("remove", lambda: container.remove(force=True)),
        ):
            try:
                action()
                if name == "remove":
                    removed = True
            except BaseException as error:
                errors.append((name, error))
        for name, error in errors:
            log(f"  [WARNING] {name}_sandbox_container({run_id}): {error}")
        if removed:
            log(f"  [sandbox] container {run_id} removed")
            # Let the fixed host port be released before another trial binds it.
            time.sleep(1)
        for _, error in errors:
            if not isinstance(error, Exception):
                pending_base_error = error
                raise error
    except BaseException as error:
        pending_base_error = error
        raise
    finally:
        if pending_base_error is not None:
            try:
                _close_docker_client(resolved_client, run_id)
            except BaseException as close_error:
                log(f"  [WARNING] close_docker_client({run_id}): {close_error}")
        else:
            _close_docker_client(resolved_client, run_id)


def stop_sandbox_container(handle) -> None:
    """Stop and remove container, then wait for port release."""
    _release_container(
        handle.container,
        handle.run_id,
        client=_resolve_handle_client(handle),
    )


def _wait_healthy(url: str, timeout: float = 30.0):
    """Poll health endpoint until container is ready."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            r = httpx.get(url, timeout=3, trust_env=False)
            if 200 <= r.status_code < 400:
                return
        except Exception:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.5, remaining))
    raise TimeoutError(f"Sandbox not healthy at {url} within {timeout}s")


def _exec_probe_succeeded(body: object) -> bool:
    if not isinstance(body, dict):
        return False
    stdout = body.get("stdout")
    # Preserve stdout-only replies, but honor an explicit command failure.
    code = body.get("exit_code", 0)
    return (
        isinstance(stdout, str)
        and stdout.strip() == "ok"
        and isinstance(code, int)
        and not isinstance(code, bool)
        and code == 0
    )


_PROBE_RETRYABLE_ERRORS = (
    httpx.HTTPError,
    httpx.InvalidURL,
    OSError,
    ValueError,
    RuntimeError,
)


def _is_retryable_probe_error(error: BaseException) -> bool:
    """Return True when *error* counts as a failed probe attempt.

    ``RuntimeError`` covers ``RecursionError`` from deeply nested JSON replies
    alongside transport, URL, decoding, and filesystem read failures.
    """
    if isinstance(error, _PROBE_RETRYABLE_ERRORS):
        return True
    return isinstance(error, RecursionError)


def _probe_reply_succeeded(response: Any) -> bool:
    """Return True only for a 200 /exec reply whose body reports echo ok."""
    if response.status_code != 200:
        return False
    return _exec_probe_succeeded(response.json())


def _probe_attempt(endpoint: str, payload: dict[str, Any]) -> bool:
    """Run one /exec probe request and treat unreadable replies as failures."""
    try:
        response = httpx.post(endpoint, json=payload, timeout=10, trust_env=False)
        return _probe_reply_succeeded(response)
    except Exception as error:
        if _is_retryable_probe_error(error):
            return False
        raise


def _probe_retry_delay(attempt: int, backoff: tuple[int, ...]) -> int:
    """Return the backoff delay after a failed probe attempt."""
    if not backoff:
        return 0
    return backoff[min(attempt, len(backoff) - 1)]


def _probe_exec(sandbox_url: str, max_attempts: int = 5) -> None:
    """Verify the container can actually execute commands (not just serve HTTP).

    After /health returns 2xx/3xx the HTTP listener is up, but internal processes
    (e.g. the shell executor) may still be initializing. Send a trivial Bash
    command and retry with exponential backoff until it succeeds. Unreadable
    replies and invalid URLs count as failed attempts.
    """
    if max_attempts < 1:
        raise ValueError(f"max_attempts must be >= 1, got {max_attempts}")
    endpoint = f"{sandbox_url}/exec"
    payload = {"command": "echo ok", "timeout_seconds": 5}
    backoff = (1, 2, 4, 4, 4)  # seconds between retries

    for attempt in range(max_attempts):
        if _probe_attempt(endpoint, payload):
            return
        if attempt < max_attempts - 1:
            wait = _probe_retry_delay(attempt, backoff)
            log(
                f"  [sandbox] probe /exec attempt {attempt + 1}/{max_attempts} "
                f"failed, retrying in {wait}s"
            )
            time.sleep(wait)

    raise TimeoutError(
        f"Sandbox at {sandbox_url} passed /health but /exec probe failed "
        f"after {max_attempts} attempts"
    )
