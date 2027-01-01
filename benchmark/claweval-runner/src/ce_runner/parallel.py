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

"""Parallel worker management for batch execution."""

from __future__ import annotations

import errno
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path

import httpx

from ._common import (_PYTHON, init_config_defaults, is_sandbox_task,
                       load_task_yaml, log)
from .mcp_mock_services import (
    _probe_health,
    _resolve_task_env_path,
    _shift_url,
    _task_service_env,
    _validate_optional_url,
    _validate_port_offset,
    _validate_ready_timeout,
    _validate_service_command,
    _validate_service_name,
    _validate_services_list,
    _validate_shifted_port,
)
from .tool_injector import ToolInjector
from .worker_paths import validate_dir_path, validate_file_path

PORT_STRIDE = 50  # port gap between adjacent worker slots

_POPEN_CLASS = subprocess.Popen
_SIGTERM: int | None = getattr(signal, "SIGTERM", None)
_SIGKILL: int | None = getattr(signal, "SIGKILL", None)


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _safe_getpgrp() -> int | None:
    """Return the caller's process group ID, or None if unavailable."""
    getpgrp = getattr(os, "getpgrp", None)
    if not callable(getpgrp):
        return None
    try:
        pgid = getpgrp()
    except OSError:
        return None
    return pgid if _is_positive_int(pgid) else None


def _isolated_pgid(proc: object) -> int | None:
    """Return *proc*'s PGID only when it leads a group distinct from ours."""
    if os.name == "nt":
        return None
    getpgid = getattr(os, "getpgid", None)
    pid = getattr(proc, "pid", None)
    if not callable(getpgid) or not _is_positive_int(pid):
        return None
    caller_pgid = _safe_getpgrp()
    if caller_pgid is None:
        return None
    try:
        pgid = getpgid(pid)
    except (ProcessLookupError, OSError, TypeError):
        return None
    return pgid if _is_positive_int(pgid) and pgid == pid and pgid != caller_pgid else None


def _reap_proc(proc: object, timeout: float = 2.0) -> None:
    try:
        proc.wait(timeout=timeout)
    except Exception:
        pass


def _wait_unreaped(proc: subprocess.Popen, timeout: float) -> bool | None:
    """Wait up to *timeout*s via non-reaping waitid, or None if unsupported."""
    if not isinstance(proc, _POPEN_CLASS) or proc.returncode is not None:
        return None
    pid = getattr(proc, "pid", None)
    if not _is_positive_int(pid):
        return None
    waitid = getattr(os, "waitid", None)
    consts = tuple(
        getattr(os, name, None)
        for name in ("P_PID", "WEXITED", "WNOWAIT", "WNOHANG")
    )
    if not callable(waitid) or not all(isinstance(c, int) for c in consts):
        return None
    p_pid, wexited, wnowait, wnohang = consts
    flags = wexited | wnowait | wnohang
    deadline = time.monotonic() + max(0.0, timeout)
    delay = 0.005
    while True:
        try:
            res = waitid(p_pid, pid, flags)
        except InterruptedError:
            continue
        except ChildProcessError:
            return True
        except OSError as exc:
            return None if exc.errno in (errno.ENOSYS, errno.EPERM, errno.EINVAL) else True
        if res is not None and getattr(res, "si_pid", 1) != 0:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.05)


def _wait_pgid_gone(killpg, pgid: int, timeout: float) -> bool:
    """Poll ``killpg(pgid, 0)`` until no processes remain in *pgid*."""
    deadline = time.monotonic() + max(0.0, timeout)
    delay = 0.005
    while True:
        try:
            killpg(pgid, 0)
        except (ProcessLookupError, OSError):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.05)


def _killpg_quiet(killpg, pgid: int, sig: int | None) -> None:
    if sig is None:
        return
    try:
        killpg(pgid, sig)
    except Exception:
        pass


def _terminate_spawned(spawned: list) -> None:
    """Stop already-spawned service processes in reverse order (best-effort)."""
    killpg = getattr(os, "killpg", None)
    caller_pgid = _safe_getpgrp()

    for item in reversed(spawned):
        if isinstance(item, tuple) and len(item) == 2:
            proc, owned_pgid = item
        else:
            proc, owned_pgid = item, _isolated_pgid(item)

        use_pgid = (
            os.name != "nt"
            and callable(killpg)
            and _SIGTERM is not None
            and _is_positive_int(owned_pgid)
            and caller_pgid is not None
            and owned_pgid != caller_pgid
        )
        if use_pgid:
            try:
                killpg(owned_pgid, _SIGTERM)
            except ProcessLookupError:
                _reap_proc(proc)
                continue
            except OSError:
                use_pgid = False

        if use_pgid:
            if isinstance(proc, _POPEN_CLASS):
                if proc.returncode is None and _wait_unreaped(proc, 3.0) is not None:
                    _killpg_quiet(killpg, owned_pgid, _SIGKILL)
                    _reap_proc(proc)
                    _wait_pgid_gone(killpg, owned_pgid, 1.0)
                    continue
                if proc.returncode is None:
                    try:
                        proc.wait(timeout=3)
                    except Exception:
                        _killpg_quiet(killpg, owned_pgid, _SIGKILL)
                        _reap_proc(proc)
                        _wait_pgid_gone(killpg, owned_pgid, 1.0)
                        continue
                if not _wait_pgid_gone(killpg, owned_pgid, 0.5):
                    _killpg_quiet(killpg, owned_pgid, _SIGKILL)
                    _wait_pgid_gone(killpg, owned_pgid, 1.0)
                continue

            try:
                proc.wait(timeout=3)
            except Exception:
                _killpg_quiet(killpg, owned_pgid, _SIGKILL)
                _reap_proc(proc)
            continue

        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            _reap_proc(proc)


def setup_parallel_workers(
    task_yamls: list[str],
    parallel: int,
    config_path: str,
    sandbox_image: str | None = None,
) -> dict:
    """Pre-register tools and agents for parallel batch execution.

    Registers per-task MCP servers in mcp.servers and generates TOOLS.md
    + mcporter config per task.

    Every task gets a sandbox container slot; Docker containers themselves
    are started per-trial in batch_runner._execute_one so each trial gets a
    clean container.

    Returns a setup dict consumed by the parallel execution loop.
    """
    injector = ToolInjector(config_path)
    return injector.setup_parallel_workers(
        task_yamls, parallel, sandbox_image=sandbox_image,
    )


def start_mock_services_with_offset(task_yaml: str, task_dir: str, port_offset: int):
    """Start mock services for a task with the given port offset."""
    port_offset = _validate_port_offset(port_offset)
    if port_offset < 0:
        raise ValueError(f"port_offset must be non-negative, got {port_offset!r}")
    normalized_yaml = str(
        validate_file_path(task_yaml, label="task_yaml", must_exist=True)
    )
    resolved_task_dir = validate_dir_path(task_dir, label="task_dir", must_exist=True)
    task = load_task_yaml(normalized_yaml) or {}
    project_root = os.path.abspath(os.path.join(str(resolved_task_dir), "..", ".."))
    services = _validate_services_list(task.get("services"))
    if port_offset < 0:
        for svc in services:
            if not isinstance(svc, dict):
                continue
            name = _validate_service_name(svc)
            _validate_shifted_port(svc, name, port_offset)
        raise ValueError(f"port_offset must be non-negative, got {port_offset!r}")
    spawned: list = []

    try:
        for svc in services:
            if not isinstance(svc, dict):
                continue
            name = _validate_service_name(svc)
            port = _validate_shifted_port(svc, name, port_offset)
            raw_health = _validate_optional_url(svc, name, "health_check")
            raw_reset = _validate_optional_url(svc, name, "reset_endpoint")
            health_check = _shift_url(raw_health, port_offset)
            _shift_url(raw_reset, port_offset)
            health_method = str(svc.get("health_check_method") or "POST").upper()

            # Check if already running (only when a health_check URL is configured)
            if health_check:
                try:
                    r = _probe_health(health_check, health_method, timeout=3)
                    if r.status_code == 200:
                        continue
                except Exception:
                    pass

            # Start service
            cmd = _validate_service_command(svc, name)
            raw_env = _task_service_env(task, svc, name)
            env = os.environ.copy()
            for k, v in raw_env.items():
                if v is None:
                    continue
                v_str = str(v)
                if v_str.startswith("tasks/"):
                    task_id = task.get("task_id")
                    v_str = _resolve_task_env_path(
                        project_root,
                        v_str,
                        name,
                        str(k),
                        task_dir=str(resolved_task_dir),
                        task_id=task_id if isinstance(task_id, str) else None,
                    )
                env[str(k)] = v_str
            env["no_proxy"] = "localhost,127.0.0.1,::1"
            env["NO_PROXY"] = "localhost,127.0.0.1,::1"

            # The child must bind the same shifted port used by this worker's
            # health check, even when the task repeats the base PORT in env.
            env["PORT"] = str(port)

            # Windows execvp exits the launcher and leaves a separate service.
            # Readiness and startup cleanup need the service's own handle.
            popen_kwargs: dict[str, object] = {
                "env": env,
                "cwd": project_root,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if os.name != "nt":
                # Apply RLIMIT_AS without a preexec_fn in the threaded runner.
                launcher = Path(__file__).with_name("_service_exec.py")
                cmd = [_PYTHON, str(launcher), *cmd]
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
            spawned.append(proc)
            spawned[-1] = (proc, _isolated_pgid(proc))

            if not health_check:
                rc = proc.poll()
                if isinstance(rc, int) and rc != 0:
                    raise RuntimeError(
                        f"mock service '{name}' exited prematurely with code {rc} "
                        f"(port {port})"
                    )
                continue

            # Wait for health
            timeout_s = _validate_ready_timeout(svc, name)
            deadline = time.monotonic() + timeout_s
            ready = False
            last_error: Exception | None = None
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                probe_timeout = min(2.0, max(0.05, remaining))
                try:
                    r = _probe_health(
                        health_check, health_method, timeout=probe_timeout
                    )
                    if r.status_code == 200:
                        ready = True
                        break
                    last_error = RuntimeError(
                        f"health check returned HTTP {r.status_code}"
                    )
                except Exception as exc:
                    last_error = exc
                rc = proc.poll()
                if isinstance(rc, int):
                    last_error = RuntimeError(
                        f"process exited prematurely with code {rc}"
                    )
                    break
                sleep_remaining = deadline - time.monotonic()
                if sleep_remaining <= 0:
                    break
                time.sleep(min(0.5, sleep_remaining))
            if not ready:
                raise RuntimeError(
                    f"mock service '{name}' failed to become healthy within "
                    f"{timeout_s}s (port {port}, health check {health_check}): "
                    f"{last_error or 'no health response before the deadline'}"
                )
    except BaseException:
        _terminate_spawned(spawned)
        raise


def reset_services_with_offset(
    task_yaml: str,
    port_offset: int,
    *,
    require_success: bool = False,
    after_start: bool = False,
) -> None:
    """Require clean state for every batch trial and each probed single-task service."""
    port_offset = _validate_port_offset(port_offset)
    if port_offset < 0:
        raise ValueError(f"port_offset must be non-negative, got {port_offset!r}")
    normalized_yaml = str(
        validate_file_path(task_yaml, label="task_yaml", must_exist=True)
    )
    task = load_task_yaml(normalized_yaml) or {}
    validated: list[tuple[str, str, bool]] = []
    for svc in _validate_services_list(task.get("services")):
        if not isinstance(svc, dict):
            continue
        name = _validate_service_name(svc)
        raw_reset_ep = _validate_optional_url(svc, name, "reset_endpoint")
        raw_health = _validate_optional_url(svc, name, "health_check")
        reset_ep = _shift_url(raw_reset_ep, port_offset)
        if not reset_ep:
            continue
        # A service without a health URL may still be starting.
        required = require_success or (after_start and bool(raw_health))
        validated.append((name, reset_ep, required))

    for name, reset_ep, required in validated:
        try:
            response = httpx.post(reset_ep, json={}, timeout=5, trust_env=False)
        except Exception as exc:
            if required:
                raise RuntimeError(
                    f"reset {name} failed ({type(exc).__name__})"
                ) from exc
            if isinstance(exc, httpx.ConnectError):
                log(
                    f"  [INFO] reset {name} skipped (service not running yet — cold start, normal)"
                )
            else:
                log(f"  [WARNING] reset {name} failed: {exc}")
            continue

        if not 200 <= response.status_code < 300:
            message = f"reset {name} returned HTTP {response.status_code}"
            if required:
                raise RuntimeError(message)
            log(f"  [WARNING] {message}")


def cleanup_parallel_workers(config_path: str, setup_info: dict, skip_dirs: bool = False):
    """Remove worker agents, MCP servers, and stop sandbox containers."""
    injector = ToolInjector(config_path)
    injector.cleanup_parallel(setup_info, skip_dirs=skip_dirs)
