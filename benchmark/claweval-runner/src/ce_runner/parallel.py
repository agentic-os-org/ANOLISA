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

import json
import os
import re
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
    _validate_optional_url,
    _validate_port_offset,
    _validate_ready_timeout,
    _validate_service_command,
    _validate_service_env,
    _validate_service_name,
    _validate_services_list,
    _validate_shifted_port,
)
from .tool_injector import ToolInjector
from .worker_paths import validate_dir_path, validate_file_path

PORT_STRIDE = 50  # port gap between adjacent worker slots


def _terminate_spawned(spawned: list) -> None:
    """Stop already-spawned service processes in reverse order (best-effort)."""
    for proc in reversed(spawned):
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
            try:
                proc.wait(timeout=2)
            except Exception:
                pass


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
            raw_env = _validate_service_env(svc, name)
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
            if os.name != "nt":
                # Apply RLIMIT_AS without a preexec_fn in the threaded runner.
                launcher = Path(__file__).with_name("_service_exec.py")
                cmd = [_PYTHON, str(launcher), *cmd]
            proc = subprocess.Popen(
                cmd, env=env, cwd=project_root,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            spawned.append(proc)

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
            while time.monotonic() < deadline:
                try:
                    r = _probe_health(health_check, health_method, timeout=2)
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
                time.sleep(0.5)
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
