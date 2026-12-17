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
from .mcp_mock_services import _parse_command, _shift_url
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


def _probe_health(url: str, method: str, timeout: float):
    """Send a single HTTP health-check request using the normalized method."""
    if method == "POST":
        return httpx.post(url, json={}, timeout=timeout)
    if method == "GET":
        return httpx.get(url, timeout=timeout)
    return httpx.request(method, url, timeout=timeout)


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
            name = svc["name"]
            port = svc["port"] + port_offset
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
            cmd = _parse_command(svc["command"])
            if not cmd:
                raise ValueError(f"mock service '{name}' has an empty command")
            env = os.environ.copy()
            env["no_proxy"] = "localhost,127.0.0.1"
            env["NO_PROXY"] = "localhost,127.0.0.1"
            env["PORT"] = str(port)
            for k, v in (svc.get("env") or {}).items():
                if v is None:
                    continue
                v_str = str(v)
                if v_str.startswith("tasks/"):
                    v_str = os.path.join(project_root, v_str)
                env[str(k)] = v_str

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
            timeout_s = svc.get("ready_timeout")
            if timeout_s is None:
                timeout_s = 15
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
    task_yaml: str, port_offset: int, *, require_success: bool = False
) -> None:
    """Require a clean service state for batch trials, but allow cold-start resets."""
    task = load_task_yaml(task_yaml) or {}
    for svc in task.get("services") or []:
        if not isinstance(svc, dict):
            continue
        name = svc["name"]
        reset_ep = _shift_url(svc.get("reset_endpoint") or "", port_offset)
        if not reset_ep:
            continue
        try:
            response = httpx.post(reset_ep, json={}, timeout=5)
        except Exception as exc:
            if require_success:
                raise RuntimeError(
                    f"reset {name} failed ({type(exc).__name__})"
                ) from exc
            # Single-task setup resets before starting its mock services.
            if isinstance(exc, httpx.ConnectError):
                log(
                    f"  [INFO] reset {name} skipped (service not running yet — cold start, normal)"
                )
            else:
                log(f"  [WARNING] reset {name} failed: {exc}")
            continue

        if not 200 <= response.status_code < 300:
            message = f"reset {name} returned HTTP {response.status_code}"
            if require_success:
                raise RuntimeError(message)
            log(f"  [WARNING] {message}")


def cleanup_parallel_workers(config_path: str, setup_info: dict, skip_dirs: bool = False):
    """Remove worker agents, MCP servers, and stop sandbox containers."""
    injector = ToolInjector(config_path)
    injector.cleanup_parallel(setup_info, skip_dirs=skip_dirs)
