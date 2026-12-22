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
import math
import os
import re
import subprocess
import time
from pathlib import Path

import httpx

from ._common import (_PYTHON, init_config_defaults, is_sandbox_task,
                       load_task_yaml, log)
from .mcp_mock_services import _parse_command, _probe_health, _shift_url
from .tool_injector import ToolInjector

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


def _validate_service_name(svc: dict) -> str:
    name = svc.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"mock service requires a non-empty string 'name', got {name!r}")
    return name


def _validate_shifted_port(svc: dict, name: str, port_offset: int) -> int:
    raw_port = svc.get("port")
    if isinstance(raw_port, bool) or not isinstance(raw_port, int):
        raise ValueError(f"mock service '{name}' requires an integer 'port', got {raw_port!r}")
    port = raw_port + port_offset
    if not 1 <= port <= 65535:
        raise ValueError(f"mock service '{name}' shifted port {port} is outside 1..65535")
    return port


def _validate_ready_timeout(svc: dict, name: str) -> int | float:
    timeout_s = svc.get("ready_timeout")
    if timeout_s is None:
        return 15
    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(timeout_s)
        or timeout_s < 0
    ):
        raise ValueError(
            f"mock service '{name}' ready_timeout must be a non-negative finite number, got {timeout_s!r}"
        )
    return timeout_s


def _resolve_task_env_path(project_root: str, raw_value: str, name: str, key: str) -> str:
    tasks_root = os.path.realpath(os.path.join(project_root, "tasks"))
    candidate = os.path.realpath(os.path.join(project_root, raw_value))
    try:
        inside = os.path.commonpath([tasks_root, candidate]) == tasks_root
    except ValueError:
        inside = False
    if not inside:
        raise ValueError(f"mock service '{name}' env '{key}' escapes tasks directory: {raw_value!r}")
    return candidate


def start_mock_services_with_offset(task_yaml: str, task_dir: str, port_offset: int):
    """Start mock services for a task with the given port offset."""
    task = load_task_yaml(task_yaml) or {}
    project_root = os.path.abspath(os.path.join(task_dir, "..", ".."))
    services = task.get("services") or []
    spawned: list = []

    try:
        for svc in services:
            if not isinstance(svc, dict):
                continue
            name = _validate_service_name(svc)
            port = _validate_shifted_port(svc, name, port_offset)
            health_check = _shift_url(svc.get("health_check") or "", port_offset)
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
            raw_command = svc.get("command")
            if not isinstance(raw_command, (str, list)) or not raw_command:
                raise ValueError(f"mock service '{name}' requires a non-empty 'command'")
            cmd = _parse_command(raw_command)
            if not cmd:
                raise ValueError(f"mock service '{name}' has an empty command")
            raw_env = svc.get("env")
            if raw_env is None:
                raw_env = {}
            if not isinstance(raw_env, dict):
                raise ValueError(f"mock service '{name}' env must be a mapping, got {type(raw_env).__name__}")
            env = os.environ.copy()
            env["no_proxy"] = "localhost,127.0.0.1"
            env["NO_PROXY"] = "localhost,127.0.0.1"
            for k, v in raw_env.items():
                if v is None:
                    continue
                v_str = str(v)
                if v_str.startswith("tasks/"):
                    v_str = _resolve_task_env_path(project_root, v_str, name, str(k))
                env[str(k)] = v_str

            # The child must bind the same shifted port used by this worker's
            # health check, even when the task repeats the base PORT in env.
            env["PORT"] = str(port)

            # Apply limits in a fresh interpreter. A preexec_fn can deadlock
            # between fork and exec when the batch runner has active threads.
            launcher = Path(__file__).with_name("_service_exec.py")
            proc = subprocess.Popen(
                [_PYTHON, str(launcher), *cmd], env=env, cwd=project_root,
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
    task = load_task_yaml(task_yaml) or {}
    for svc in task.get("services") or []:
        if not isinstance(svc, dict):
            continue
        name = _validate_service_name(svc)
        reset_ep = _shift_url(svc.get("reset_endpoint") or "", port_offset)
        if not reset_ep:
            continue
        # A service without a health URL may still be starting.
        required = require_success or (after_start and bool(svc.get("health_check")))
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
