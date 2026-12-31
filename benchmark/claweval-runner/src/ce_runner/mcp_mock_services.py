#!/usr/bin/env python3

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

"""MCP server wrapping claw-eval mock services.

Reads a task.yaml, starts declared mock services, exposes their APIs as MCP tools.
Also exposes HTTP /audit and /reset endpoints for claw-eval grading compatibility.

Usage:
    python mcp_mock_services.py --task-yaml /path/to/task.yaml [--http-port PORT]
"""

from __future__ import annotations

import argparse
import errno
import inspect
import ipaddress
import json
import keyword
import math
import os
import shlex
import signal
import subprocess
import sys
import time
import threading
from pathlib import Path
from typing import Any, Awaitable, Callable, List, TypeVar
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlsplit

import httpx

if __package__:
    from .worker_paths import has_control_chars, validate_file_path
else:  # Direct CLI or a sibling import from session_trace_converter.py.
    from worker_paths import has_control_chars, validate_file_path

try:
    import yaml

    if __package__:
        from .yaml_validation import load_yaml_unique
    else:
        from yaml_validation import load_yaml_unique
except ImportError:
    print("pyyaml required: pip install pyyaml", file=sys.stderr)
    sys.exit(1)


def _validate_mock_task_yaml(value: object, *, label: str = "task_yaml_path") -> Path:
    """Validate and expand a mock-service task YAML path before opening it."""
    if isinstance(value, (str, os.PathLike)) and has_control_chars(
        os.fsdecode(os.fspath(value))
    ):
        raise ValueError(f"{label} must not contain control characters")
    return validate_file_path(value, label=label, must_exist=True)


_JSON_TYPE_MAP = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "object": dict,
    "array": list,
}


def _python_type_for(prop_info: dict | None) -> Any:
    """Map a JSON schema property definition to a Python type annotation."""
    if not isinstance(prop_info, dict):
        return str
    json_type = prop_info.get("type", "string")
    if json_type == "array":
        items = prop_info.get("items") or {}
        items_type = items.get("type") if isinstance(items, dict) else None
        if items_type and items_type in _JSON_TYPE_MAP:
            return List[_JSON_TYPE_MAP[items_type]]
        return list
    return _JSON_TYPE_MAP.get(json_type, str)


_Result = TypeVar("_Result")


def build_tool_handler(
    call_fn: Callable[..., Awaitable[_Result]],
    tool_name: str,
    props: dict | None,
    req_fields: list | None,
) -> Callable[..., Awaitable[_Result]]:
    """Build a FastMCP handler whose signature reflects the task schema."""
    props = props if isinstance(props, dict) else {}
    req_fields = req_fields if isinstance(req_fields, list) else list(req_fields or [])
    parameters = []
    unset_optional = set()
    for name, prop_info in props.items():
        prop_dict = prop_info if isinstance(prop_info, dict) else {}
        py_type = _python_type_for(prop_dict)
        if name in req_fields:
            parameter = inspect.Parameter(
                name, inspect.Parameter.KEYWORD_ONLY, annotation=py_type
            )
        else:
            if "default" not in prop_dict:
                unset_optional.add(name)
            # A concrete annotation keeps the top-level FastMCP schema type.
            parameter = inspect.Parameter(
                name,
                inspect.Parameter.KEYWORD_ONLY,
                default=prop_dict.get("default"),
                annotation=py_type,
            )
        parameters.append(parameter)

    async def handler(**kwargs: Any) -> _Result:
        filtered_kwargs = {
            name: value
            for name, value in kwargs.items()
            if value is not None or name not in unset_optional
        }
        return await call_fn(tool_name, **filtered_kwargs)

    handler.__signature__ = inspect.Signature(parameters)
    return handler


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _is_loopback_url(url: str) -> bool:
    """Return True when *url* targets a loopback host."""
    try:
        host = urlsplit(url).hostname or ""
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _probe_health(url: str, method: str, timeout: float) -> httpx.Response:
    """Probe the configured endpoint with a valid read-only request."""
    local = _is_loopback_url(url)
    if method == "POST":
        if local:
            parts = urlsplit(url)
            # The pinned mocks exempt health probes from error injection.
            headers = {"X-Health-Check": "1"}
            if parts.path == "/calendar/events":
                # Omitting the body selects the default date. {} requires one.
                return httpx.post(url, headers=headers, timeout=timeout, trust_env=False)
            if parts.path in {"/contacts/search", "/kb/search"}:
                return httpx.post(
                    url,
                    json={"query": "__ce_health_check__"},
                    headers=headers,
                    timeout=timeout,
                    trust_env=False,
                )
        return httpx.post(url, json={}, timeout=timeout, trust_env=not local)
    if method == "GET":
        return httpx.get(url, timeout=timeout, trust_env=not local)
    return httpx.request(method, url, timeout=timeout, trust_env=not local)


def _shift_url(url: str | None, offset: int) -> str:
    """Offset the explicit port of a loopback authority, leaving the payload intact."""
    if not url or not offset:
        return url or ""
    try:
        parts = urlsplit(url)
        if parts.hostname not in _LOOPBACK_HOSTS:
            return url
        port = parts.port
    except ValueError:
        return url
    if port is None:
        return url
    shifted = port + offset
    if not 1 <= shifted <= 65535:
        raise ValueError(
            f"shifted loopback URL port {shifted} is outside 1..65535: {url!r}"
        )
    # Replace only the port, preserving user info, case and empty ?/# markers.
    authority = f"{parts.netloc.rsplit(':', 1)[0]}:{shifted}"
    return url.replace("//" + parts.netloc, "//" + authority, 1)


def _validate_port_offset(port_offset: Any) -> int:
    if isinstance(port_offset, bool) or not isinstance(port_offset, int):
        raise ValueError(f"port_offset must be an integer, got {port_offset!r}")
    return port_offset


def _validate_services_list(services: Any) -> list:
    if services is None:
        return []
    if not isinstance(services, list):
        kind = type(services).__name__
        raise ValueError(f"task 'services' must be a list when provided, got {kind}")
    return services


def _validate_tool_definition(tool: object, index: int) -> None:
    """Reject tool entries that would crash MCP tool registration later."""
    if not isinstance(tool, dict):
        raise ValueError(
            f"tools[{index}] must be a mapping, got {type(tool).__name__}"
        )
    name = tool.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"tools[{index}] must declare a non-empty string name")
    schema = tool.get("input_schema")
    if not isinstance(schema, dict):
        return
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for prop_name in properties:
            if (
                not isinstance(prop_name, str)
                or not prop_name.isidentifier()
                or keyword.iskeyword(prop_name)
                or prop_name.startswith("_")
                or prop_name == "model_config"
            ):
                raise ValueError(
                    f"tool {name!r} input_schema property {prop_name!r} "
                    "cannot be used as a mock tool parameter name"
                )
    required = schema.get("required")
    if required is not None and not isinstance(required, list):
        raise ValueError(f"tool {name!r} input_schema.required must be a list")


def _validate_tools_list(tools: Any) -> list:
    if tools is None:
        return []
    if not isinstance(tools, list):
        kind = type(tools).__name__
        raise ValueError(f"task 'tools' must be a list when provided, got {kind}")
    for index, tool in enumerate(tools):
        _validate_tool_definition(tool, index)
    return tools


def _validate_service_name(svc: dict) -> str:
    name = svc.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(
            f"mock service requires a non-empty string 'name', got {name!r}"
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError(
            f"mock service 'name' must not contain control characters, got {name!r}"
        )
    return name


def _validate_shifted_port(svc: dict, name: str, port_offset: int) -> int:
    raw_port = svc.get("port")
    if isinstance(raw_port, bool) or not isinstance(raw_port, int):
        raise ValueError(
            f"mock service '{name}' requires an integer 'port', got {raw_port!r}"
        )
    port = raw_port + port_offset
    if not 1 <= port <= 65535:
        raise ValueError(
            f"mock service '{name}' shifted port {port} is outside 1..65535"
        )
    return port


def _validate_ready_timeout(svc: dict, name: str) -> float:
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
            f"mock service '{name}' ready_timeout must be a non-negative "
            f"finite number, got {timeout_s!r}"
        )
    return timeout_s


def _validate_optional_url(svc: dict, name: str, field: str) -> str:
    raw = svc.get(field)
    if raw is None:
        return ""
    if not isinstance(raw, str):
        kind = type(raw).__name__
        raise ValueError(
            f"mock service '{name}' '{field}' must be a string when provided, "
            f"got {kind}"
        )
    return raw


def _validate_service_command(svc: dict, name: str) -> list[str]:
    raw_command = svc.get("command")
    if not isinstance(raw_command, (str, list)) or not raw_command:
        raise ValueError(f"mock service '{name}' requires a non-empty 'command'")
    cmd = _parse_command(raw_command)
    if not cmd:
        raise ValueError(f"mock service '{name}' has an empty command")
    return cmd


def _validate_service_env(svc: dict, name: str) -> dict:
    raw_env = svc.get("env")
    if raw_env is None:
        return {}
    if not isinstance(raw_env, dict):
        kind = type(raw_env).__name__
        raise ValueError(f"mock service '{name}' env must be a mapping, got {kind}")
    return raw_env


# These stock graders match names and titles from the task's own catalog.
# The matching service scripts otherwise load a different task by default.
_CATALOG_FILES = {
    "inventory": "products.json",
    "rss": "articles.json",
    "crm": "customers.json",
}


def _task_service_env(task: dict, svc: dict, name: str) -> dict:
    """Use the same catalog declaration for both launchers and batch resume."""
    env = _validate_service_env(svc, name)
    filename = _CATALOG_FILES.get(name)
    key = f"{name.upper()}_FIXTURES"
    if not filename or key in env or key in os.environ:
        return env

    task_id = task.get("task_id")
    files = task.get("sandbox_files")
    catalog = f"fixtures/{name}/{filename}"
    if not isinstance(task_id, str) or not task_id:
        return env
    if not isinstance(files, list) or catalog not in files:
        return env

    # Custom service commands may interpret the same variable differently.
    command = svc.get("command")
    if not isinstance(command, (str, list)):
        return env
    argv = _parse_command(command)
    if (
        len(argv) != 2
        or argv[0] not in ("python", "python3")
        or argv[1] != f"mock_services/{name}/server.py"
    ):
        return env
    # Leave resolution, relocation and missing-input checks to the same
    # path as an explicit task-local override. Do not mutate task.yaml.
    return {**env, key: f"tasks/{task_id}/{catalog}"}


def _resolve_task_env_path(
    project_root: str,
    raw_value: str,
    name: str,
    key: str,
    *,
    task_dir: str | None = None,
    task_id: str | None = None,
    require_selected_input: bool = True,
) -> str:
    tasks_root = os.path.realpath(os.path.join(project_root, "tasks"))
    candidate = os.path.realpath(os.path.join(project_root, raw_value))
    selected = os.path.realpath(task_dir) if task_dir else None
    if selected and isinstance(task_id, str) and task_id:
        prefix = f"tasks/{task_id}"
        if raw_value == prefix or raw_value.startswith(prefix + "/"):
            rest = raw_value[len(prefix):].lstrip("/")
            target = os.path.realpath(
                os.path.join(selected, rest) if rest else selected
            )
            try:
                in_task = os.path.commonpath([selected, target]) == selected
            except ValueError:
                in_task = False
            if in_task:
                try:
                    inside = os.path.commonpath([tasks_root, target]) == tasks_root
                except ValueError:
                    inside = False
                if not inside:
                    raise ValueError(
                        f"mock service '{name}' env '{key}' escapes tasks directory: "
                        f"{raw_value!r}"
                    )
                if require_selected_input and not os.path.exists(target):
                    raise ValueError(
                        f"mock service '{name}' env '{key}' configured input is "
                        f"unavailable: {raw_value!r}"
                    )
                return target
    try:
        inside = os.path.commonpath([tasks_root, candidate]) == tasks_root
    except ValueError:
        inside = False
    if not inside:
        raise ValueError(
            f"mock service '{name}' env '{key}' escapes tasks directory: {raw_value!r}"
        )
    return candidate


def _parse_command(command: str | list | tuple) -> list[str]:
    """Parse a service command string/sequence into an argv list."""
    if isinstance(command, (list, tuple)):
        return [str(part) for part in command]
    cmd_str = str(command)
    posix = os.name != "nt"
    tokens = shlex.split(cmd_str, posix=posix)
    if not posix:
        cleaned = []
        for token in tokens:
            if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
                token = token[1:-1]
            cleaned.append(token)
        tokens = cleaned
    return tokens


class MockServiceManager:
    """Manages claw-eval mock service processes + exposes them via HTTP and MCP."""

    _POPEN_CLASS = subprocess.Popen
    _SIGTERM: int | None = getattr(signal, "SIGTERM", None)
    _SIGKILL: int | None = getattr(signal, "SIGKILL", None)

    def __init__(self, task_yaml_path: str | Path, port_offset: int = 0) -> None:
        validated_yaml = _validate_mock_task_yaml(task_yaml_path, label="task_yaml_path")
        self.task_yaml_path = validated_yaml.resolve()
        self.task_dir = self.task_yaml_path.parent
        # task YAML is at: claw-eval/tasks/<ID>/task.yaml
        # project root (claw-eval/) is parent.parent.parent
        self.project_root = self.task_yaml_path.parent.parent.parent
        self.port_offset = _validate_port_offset(port_offset)
        if self.port_offset < 0:
            raise ValueError(f"port_offset must be non-negative, got {self.port_offset!r}")

        try:
            with open(self.task_yaml_path, encoding="utf-8-sig") as f:
                loaded = load_yaml_unique(f)
        except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError) as exc:
            raise ValueError(
                f"Failed to read --task-yaml {self.task_yaml_path}: {exc}"
            ) from exc
        except RecursionError as exc:
            raise ValueError(
                f"Failed to read --task-yaml {self.task_yaml_path}: YAML nesting is too deep"
            ) from exc
        self.task = loaded if isinstance(loaded, dict) else {}

        self.services = _validate_services_list(self.task.get("services"))
        self.processes: list[subprocess.Popen] = []
        self._process_pgids: dict[int, int] = {}
        self._audit_log: list[dict] = []

        # Build tool -> endpoint map (first-match wins, apply port offset to URLs)
        tools = _validate_tools_list(self.task.get("tools"))
        endpoints: dict[str, dict] = {}
        for ep in self.task.get("tool_endpoints") or []:
            if isinstance(ep, dict) and ep.get("tool_name"):
                endpoints.setdefault(ep["tool_name"], ep)
        self.tool_endpoints = []
        for tool in tools:
            name = tool["name"]
            ep = endpoints.get(name)
            entry = dict(tool)
            if ep:
                entry["endpoint_url"] = _shift_url(ep.get("url") or "", port_offset)
                entry["endpoint_method"] = str(ep.get("method") or "POST").upper()
            self.tool_endpoints.append(entry)

    # ---- Service lifecycle ----

    def start_all(self) -> None:
        try:
            for svc in self.services:
                if not isinstance(svc, dict):
                    continue
                self._start_service(svc)
        except BaseException:
            self.stop_all()
            raise

    def _start_service(self, svc: dict) -> None:
        name = _validate_service_name(svc)
        port = _validate_shifted_port(svc, name, self.port_offset)
        raw_health = _validate_optional_url(svc, name, "health_check")
        raw_reset = _validate_optional_url(svc, name, "reset_endpoint")
        health_check = _shift_url(raw_health, self.port_offset)
        _shift_url(raw_reset, self.port_offset)
        health_method = str(svc.get("health_check_method") or "POST").upper()

        cmd = _validate_service_command(svc, name)
        raw_env = _task_service_env(self.task, svc, name)
        timeout = _validate_ready_timeout(svc, name)
        env = os.environ.copy()
        for k, v in raw_env.items():
            if v is None:
                continue
            v_str = str(v)
            if v_str.startswith("tasks/"):
                task_id = self.task.get("task_id")
                v_str = _resolve_task_env_path(
                    str(self.project_root),
                    v_str,
                    name,
                    str(k),
                    task_dir=str(self.task_dir),
                    task_id=task_id if isinstance(task_id, str) else None,
                )
            env[str(k)] = v_str
        env["no_proxy"] = "localhost,127.0.0.1,::1"
        env["NO_PROXY"] = "localhost,127.0.0.1,::1"
        env["PORT"] = str(port)

        if health_check and self._is_healthy(health_check, health_method):
            print(f"[mcp-mock] '{name}' already running on :{port}", file=sys.stderr)
            return

        print(f"[mcp-mock] Starting '{name}': {' '.join(cmd)} (port {port})", file=sys.stderr)
        popen_kwargs: dict[str, Any] = {
            "env": env,
            "cwd": str(self.project_root),
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        else:
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if creationflags:
                popen_kwargs["creationflags"] = creationflags
        proc = subprocess.Popen(cmd, **popen_kwargs)
        self.processes.append(proc)
        pgids = getattr(self, "_process_pgids", None)
        if isinstance(pgids, dict):
            owned_pgid = self._isolated_pgid(proc)
            if owned_pgid is not None:
                pgids[id(proc)] = owned_pgid
            else:
                pgids.pop(id(proc), None)

        if not health_check:
            rc = proc.poll()
            if isinstance(rc, int) and rc != 0:
                raise RuntimeError(
                    f"mock service '{name}' exited prematurely with code {rc} "
                    f"(port {port})"
                )
            return

        # Give it a moment to start unless it already exited
        if not isinstance(proc.poll(), int):
            time.sleep(1)

        if self._wait_health(health_check, health_method, timeout, proc=proc):
            print(f"[mcp-mock] '{name}' ready on :{port}", file=sys.stderr)
            return

        rc = proc.poll()
        if isinstance(rc, int):
            raise RuntimeError(
                f"mock service '{name}' exited prematurely with code {rc} "
                f"(port {port}, health check {health_check})"
            )
        raise RuntimeError(
            f"mock service '{name}' failed to become healthy within "
            f"{timeout}s (port {port}, health check {health_check})"
        )

    @staticmethod
    def _is_valid_pgid(value: object) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value > 1

    @staticmethod
    def _safe_getpgrp() -> int | None:
        getpgrp = getattr(os, "getpgrp", None)
        if not callable(getpgrp):
            return None
        try:
            pgid = getpgrp()
        except OSError:
            return None
        return pgid if isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 0 else None

    @classmethod
    def _isolated_pgid(cls, proc: object) -> int | None:
        if os.name == "nt":
            return None
        getpgid = getattr(os, "getpgid", None)
        pid = getattr(proc, "pid", None)
        caller_pgid = cls._safe_getpgrp()
        if not callable(getpgid) or not cls._is_valid_pgid(pid) or caller_pgid is None:
            return None
        try:
            pgid = getpgid(pid)
        except (ProcessLookupError, OSError, TypeError):
            return None
        return pgid if cls._is_valid_pgid(pgid) and pgid == pid and pgid != caller_pgid else None

    @classmethod
    def _wait_unreaped(cls, proc: subprocess.Popen, timeout: float) -> bool | None:
        if not isinstance(proc, cls._POPEN_CLASS) or proc.returncode is not None:
            return None
        pid = getattr(proc, "pid", None)
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return None
        waitid = getattr(os, "waitid", None)
        consts = tuple(getattr(os, n, None) for n in ("P_PID", "WEXITED", "WNOWAIT", "WNOHANG"))
        if not callable(waitid) or not all(isinstance(c, int) for c in consts):
            return None
        flags = consts[1] | consts[2] | consts[3]
        deadline, delay = time.monotonic() + max(0.0, timeout), 0.005
        while True:
            try:
                res = waitid(consts[0], pid, flags)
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

    @staticmethod
    def _wait_pgid_gone(killpg: Any, pgid: int, timeout: float) -> bool:
        deadline, delay = time.monotonic() + max(0.0, timeout), 0.005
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

    @classmethod
    def _killpg_and_reap(
        cls,
        killpg: Any,
        pgid: int,
        proc: Any,
        *,
        wait_pgid: bool,
        ignore_base_exc: bool = False,
    ) -> None:
        def _send_kill() -> None:
            if cls._SIGKILL is not None:
                try:
                    killpg(pgid, cls._SIGKILL)
                except Exception:
                    pass

        def _reap() -> None:
            try:
                proc.wait(timeout=2)
            except Exception:
                pass

        steps: list[Callable[[], Any]] = [_send_kill, _reap]
        if wait_pgid:
            steps.append(lambda: cls._wait_pgid_gone(killpg, pgid, 1.0))
        for step in steps:
            if ignore_base_exc:
                try:
                    step()
                except BaseException:
                    pass
            else:
                step()

    @classmethod
    def _terminate_service_process(cls, proc: Any, pgid: int | None = None) -> None:
        killpg = getattr(os, "killpg", None)
        caller_pgid = cls._safe_getpgrp()
        pid = getattr(proc, "pid", None)
        has_int_pid = isinstance(pid, int) and not isinstance(pid, bool)
        target_pgid: int | None = (
            pgid
            if (
                os.name != "nt"
                and callable(killpg)
                and cls._SIGTERM is not None
                and isinstance(pgid, int)
                and not isinstance(pgid, bool)
                and pgid > 1
                and caller_pgid is not None
                and pgid != caller_pgid
                and (not has_int_pid or pgid == pid)
            )
            else None
        )
        is_real_popen = isinstance(proc, cls._POPEN_CLASS) and (
            proc.returncode is None or isinstance(proc.returncode, int)
        )
        if target_pgid is not None:
            try:
                killpg(target_pgid, cls._SIGTERM)
            except ProcessLookupError:
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
                return
            except OSError:
                target_pgid = None
            except BaseException:
                cls._killpg_and_reap(
                    killpg, target_pgid, proc, wait_pgid=is_real_popen, ignore_base_exc=True
                )
                raise

        if target_pgid is not None:
            if is_real_popen:
                try:
                    if proc.returncode is None and cls._wait_unreaped(proc, 3.0) is not None:
                        cls._killpg_and_reap(killpg, target_pgid, proc, wait_pgid=True)
                        return
                    if proc.returncode is None:
                        try:
                            proc.wait(timeout=3)
                        except Exception:
                            cls._killpg_and_reap(killpg, target_pgid, proc, wait_pgid=True)
                            return
                    if not cls._wait_pgid_gone(killpg, target_pgid, 0.5):
                        cls._killpg_and_reap(killpg, target_pgid, proc, wait_pgid=True)
                    return
                except BaseException:
                    cls._killpg_and_reap(
                        killpg, target_pgid, proc, wait_pgid=True, ignore_base_exc=True
                    )
                    raise

            try:
                proc.wait(timeout=3)
                return
            except Exception:
                cls._killpg_and_reap(killpg, target_pgid, proc, wait_pgid=False)
                return
            except BaseException:
                cls._killpg_and_reap(
                    killpg, target_pgid, proc, wait_pgid=False, ignore_base_exc=True
                )
                raise

        interrupted: BaseException | None = None
        try:
            proc.terminate()
        except Exception:
            pass
        except BaseException as exc:
            interrupted = exc

        if interrupted is None:
            try:
                proc.wait(timeout=3)
                return
            except Exception:
                pass
            except BaseException as exc:
                interrupted = exc

        for step in (lambda: proc.kill(), lambda: proc.wait(timeout=2)):
            try:
                step()
            except Exception:
                pass
            except BaseException as exc:
                if interrupted is None:
                    interrupted = exc
        if interrupted is not None:
            raise interrupted

    def stop_all(self) -> None:
        pgids = getattr(self, "_process_pgids", None)
        saved_exc: BaseException | None = None
        try:
            for proc in reversed(list(self.processes)):
                try:
                    pgid = pgids.get(id(proc)) if isinstance(pgids, dict) else None
                    if pgid is None:
                        pgid = self._isolated_pgid(proc)
                    self._terminate_service_process(proc, pgid)
                except Exception:
                    pass
                except BaseException as exc:
                    if saved_exc is None:
                        saved_exc = exc
        finally:
            self.processes.clear()
            if isinstance(pgids, dict):
                pgids.clear()
        if saved_exc is not None:
            raise saved_exc

    def _service_ports(self, svc: dict) -> set[int]:
        """Return all shifted ports associated with a service definition."""
        ports: set[int] = set()
        port = svc.get("port")
        if isinstance(port, int) and not isinstance(port, bool):
            ports.add(port + self.port_offset)
        for key in ("reset_endpoint", "health_check"):
            raw_url = svc.get(key)
            if isinstance(raw_url, str) and raw_url:
                try:
                    parsed = urlsplit(_shift_url(raw_url, self.port_offset))
                    if parsed.port is not None:
                        ports.add(parsed.port)
                except ValueError:
                    pass
        return ports

    def _prune_audit_ports(self, ports: set[int]) -> None:
        if not ports:
            return
        kept: list[dict] = []
        for entry in self._audit_log:
            url = entry.get("url") or ""
            try:
                entry_port = urlsplit(url).port
            except ValueError:
                entry_port = None
            if entry_port not in ports:
                kept.append(entry)
        self._audit_log = kept

    def _reset_single_endpoint(self, svc_name: str, url: str) -> None:
        try:
            resp = httpx.post(url, json={}, timeout=5, trust_env=False)
        except Exception as exc:
            raise RuntimeError(
                f"reset '{svc_name}' failed ({type(exc).__name__}: {exc})"
            ) from exc
        if not 200 <= resp.status_code < 300:
            raise RuntimeError(
                f"reset '{svc_name}' returned HTTP {resp.status_code}"
            )

    def reset_all(self) -> None:
        """Reset all mock services and prune audit entries only for succeeded resets."""
        validated: list[tuple[dict, str, str]] = []
        for svc in self.services:
            if not isinstance(svc, dict):
                continue
            svc_name = _validate_service_name(svc)
            raw_reset_ep = _validate_optional_url(svc, svc_name, "reset_endpoint")
            reset_url = _shift_url(raw_reset_ep, self.port_offset)
            validated.append((svc, svc_name, reset_url))

        reset_ports: set[int] = set()
        failed_ports: set[int] = set()
        errors: list[str] = []
        for svc, svc_name, reset_url in validated:
            svc_ports = self._service_ports(svc)
            if reset_url:
                try:
                    self._reset_single_endpoint(svc_name, reset_url)
                except RuntimeError as exc:
                    errors.append(str(exc))
                    failed_ports.update(svc_ports)
                    continue
            reset_ports.update(svc_ports)

        if not errors:
            self._audit_log.clear()
            return

        self._prune_audit_ports(reset_ports - failed_ports)
        raise RuntimeError("; ".join(errors))

    def reset_service(self, svc_name: str) -> bool:
        """Reset a single mock service and prune only its audit log entries on success."""
        matched = [
            svc for svc in self.services
            if isinstance(svc, dict) and svc.get("name") == svc_name
        ]
        if not matched:
            return False

        validated: list[tuple[dict, str]] = []
        for svc in matched:
            raw_reset_ep = _validate_optional_url(svc, svc_name, "reset_endpoint")
            reset_url = _shift_url(raw_reset_ep, self.port_offset)
            validated.append((svc, reset_url))

        reset_ports: set[int] = set()
        failed_ports: set[int] = set()
        errors: list[str] = []
        for svc, reset_url in validated:
            svc_ports = self._service_ports(svc)
            if reset_url:
                try:
                    self._reset_single_endpoint(svc_name, reset_url)
                except RuntimeError as exc:
                    errors.append(str(exc))
                    failed_ports.update(svc_ports)
                    continue
            reset_ports.update(svc_ports)

        self._prune_audit_ports(reset_ports - failed_ports)
        if errors:
            raise RuntimeError("; ".join(errors))

        return True

    def get_audit_data(self) -> dict[str, Any]:
        """Build audit data in claw-eval format for grading.

        Returns dict keyed by service name, each containing:
        - calls: list of tool calls with endpoint, request_body, response_body, timestamp
        """
        # Group audit entries by service
        service_calls: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for entry in self._audit_log:
            url = entry.get("url") or ""
            try:
                parsed = urlsplit(url)
                url_port = parsed.port
            except ValueError:
                continue
            if url_port is None:
                continue
            endpoint = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
            # Find which service this URL belongs to
            for svc in self.services:
                if not isinstance(svc, dict):
                    continue
                port = svc.get("port")
                if isinstance(port, int) and not isinstance(port, bool):
                    actual_port = port + self.port_offset
                    if url_port == actual_port:
                        svc_name = svc["name"]
                        bucket = service_calls.setdefault(svc_name, {"calls": []})
                        # Convert to claw-eval audit format
                        bucket["calls"].append({
                            "endpoint": endpoint,
                            "request_body": entry.get("request", {}),
                            "response_body": entry.get("response"),
                            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(entry["timestamp"])),
                        })
                        break

        return service_calls

    def _is_healthy(self, url: str, method: str = "POST") -> bool:
        if not url:
            return True
        method = str(method or "POST").upper()
        try:
            resp = _probe_health(url, method, timeout=3)
            return resp.status_code == 200
        except Exception:
            return False

    def _wait_health(
        self,
        url: str,
        method: str,
        timeout: int | float,
        proc: subprocess.Popen | None = None,
    ) -> bool:
        if not url:
            if proc is not None:
                rc = proc.poll()
                if isinstance(rc, int) and rc != 0:
                    return False
            return True
        deadline = time.monotonic() + timeout
        while True:
            if self._is_healthy(url, method):
                return True
            if proc is not None and isinstance(proc.poll(), int):
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.5, remaining))

    # ---- Service calls ----

    async def call_tool(self, tool_name: str, **kwargs) -> str:
        """Keep the JSON text interface for direct callers."""
        text, _ = await self._call_tool(tool_name, **kwargs)
        return text

    async def _call_tool(self, tool_name: str, **kwargs: Any) -> tuple[str, int]:
        """Return the response and status together, even for concurrent calls."""
        ep_map = {t["name"]: t for t in self.tool_endpoints}
        ep = ep_map.get(tool_name)
        if not ep:
            return json.dumps({"error": f"Unknown tool: {tool_name}"}), 500

        url = ep.get("endpoint_url")
        if not url:
            return json.dumps({"error": f"Tool {tool_name} has no configured endpoint"}), 500
        method = str(ep.get("endpoint_method") or "POST").upper()

        schema = ep.get("input_schema") or {}
        declared_props = schema.get("properties") if isinstance(schema, dict) else None
        has_kwargs_prop = isinstance(declared_props, dict) and "kwargs" in declared_props

        # MCP may wrap all parameters in a single 'kwargs' field.
        # Unwrap it unless the tool schema explicitly declares a 'kwargs' property.
        if len(kwargs) == 1 and "kwargs" in kwargs and not has_kwargs_prop:
            inner = kwargs["kwargs"]
            if isinstance(inner, str):
                # kwargs might be a JSON string
                try:
                    inner = json.loads(inner)
                except (json.JSONDecodeError, TypeError):
                    inner = {}
            kwargs = inner if isinstance(inner, dict) else {}

        try:
            async with httpx.AsyncClient(
                timeout=30,
                trust_env=not _is_loopback_url(url),
            ) as client:
                resp = await client.request(
                    method,
                    url,
                    params=kwargs if method in {"GET", "HEAD"} else None,
                    json=kwargs if method not in {"GET", "HEAD"} else None,
                )
                if resp.content == b"":
                    result: Any = {}
                else:
                    try:
                        result = resp.json()
                    except (json.JSONDecodeError, ValueError):
                        result = {
                            "status_code": resp.status_code,
                            "body": resp.text,
                        }
                self._audit_log.append({
                    "tool": tool_name, "url": url, "method": method,
                    "request": kwargs, "response": result, "status": resp.status_code,
                    "timestamp": time.time(),
                })
                return json.dumps(result, ensure_ascii=False, indent=2), resp.status_code
        except Exception as e:
            return json.dumps({"error": f"Call failed: {e}"}), 500

    @property
    def audit_log(self) -> list[dict]:
        return list(self._audit_log)


class AuditHTTPServer:
    """HTTP server exposing /audit and /reset endpoints for claw-eval grading."""

    def __init__(self, manager: MockServiceManager, port: int = 17090):
        self.manager = manager
        self.port = port
        self.server = None
        self.thread = None

    def _create_handler(self):
        """Create handler class with closure over manager."""
        manager = self.manager

        class AuditHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = urlsplit(self.path).path
                if path == "/audit":
                    audit_data = manager.get_audit_data()
                    # Return all services combined (claw-eval expects per-service keys)
                    self._send_json(200, audit_data)
                elif path == "/health":
                    self._send_json(200, {"status": "ok"})
                else:
                    # Try to match /<service>/audit pattern
                    parts = path.strip("/").split("/")
                    if len(parts) == 2 and parts[1] == "audit":
                        svc_name = parts[0]
                        audit_data = manager.get_audit_data()
                        self._send_json(200, audit_data.get(svc_name, {"calls": []}))
                    else:
                        self._send_json(404, {"error": "not found"})

            def do_POST(self):
                path = urlsplit(self.path).path
                if path == "/reset":
                    try:
                        manager.reset_all()
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                        return
                    except RuntimeError as exc:
                        self._send_json(502, {"error": str(exc)})
                        return
                    self._send_json(200, {"status": "reset"})
                else:
                    # Try to match /<service>/reset pattern
                    parts = path.strip("/").split("/")
                    if len(parts) == 2 and parts[1] == "reset":
                        svc_name = parts[0]
                        try:
                            found = manager.reset_service(svc_name)
                        except ValueError as exc:
                            self._send_json(400, {"error": str(exc)})
                            return
                        except RuntimeError as exc:
                            self._send_json(502, {"error": str(exc)})
                            return
                        if found:
                            self._send_json(200, {"status": "reset"})
                        else:
                            self._send_json(404, {"error": f"Unknown service: {svc_name}"})
                    else:
                        self._send_json(404, {"error": "not found"})

            def _send_json(self, status_code: int, data: dict):
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def log_message(self, format, *args):
                # Suppress default logging
                pass

        return AuditHandler

    def start(self):
        """Start HTTP server in background thread."""
        handler = self._create_handler()
        self.server = HTTPServer(("127.0.0.1", self.port), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        print(f"[mcp-mock] Audit HTTP server started on http://127.0.0.1:{self.port}", file=sys.stderr)

    def stop(self):
        """Stop HTTP server."""
        server = self.server
        self.server = None
        if server is not None:
            try:
                server.shutdown()
            finally:
                server.server_close()
        thread = self.thread
        self.thread = None
        if thread is not None:
            try:
                thread.join(timeout=3)
            except RuntimeError:
                pass


def main():
    def _task_yaml_arg(value: str) -> str:
        try:
            return str(_validate_mock_task_yaml(value, label="--task-yaml"))
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--task-yaml", required=True, type=_task_yaml_arg)
    parser.add_argument("--http-port", type=int, default=17090,
                        help="Port for audit HTTP server (default: 17090)")
    parser.add_argument("--mcp-only", action="store_true",
                        help="Run MCP server only (no audit HTTP server)")
    parser.add_argument("--no-start-services", action="store_true",
                        help="Don't start mock services (assume they're already running)")
    parser.add_argument("--port-offset", type=int, default=0,
                        help="Offset for all service ports (enables parallel runs)")
    args = parser.parse_args()

    try:
        manager = MockServiceManager(args.task_yaml, port_offset=args.port_offset)
    except ValueError as exc:
        parser.error(str(exc))
    task_id = manager.task.get("task_id", "?")
    print(f"[mcp-mock] Task: {task_id}", file=sys.stderr)
    print(f"[mcp-mock] Services: {len(manager.services)}, Tools: {len(manager.tool_endpoints)}", file=sys.stderr)

    audit_server = None
    try:
        # Start mock services BEFORE MCP server (unless disabled)
        if not args.no_start_services:
            manager.start_all()
        else:
            print("[mcp-mock] Skipping service start (assuming already running)", file=sys.stderr)

        # Start audit HTTP server (for claw-eval grading) unless --mcp-only
        if not args.mcp_only:
            audit_server = AuditHTTPServer(manager, port=args.http_port)
            audit_server.start()

        # Now create and run the MCP server
        from mcp.server.fastmcp import FastMCP
        from mcp.types import CallToolResult, TextContent

        async def call_mock(name: str, /, **kwargs: Any) -> str | CallToolResult:
            text, status = await manager._call_tool(name, **kwargs)
            if status < 400:
                return text
            return CallToolResult(
                content=[TextContent(type="text", text=text)],
                isError=True,
                structuredContent={"clawEvalStatus": status},
            )

        mcp = FastMCP(
            name=f"claw-eval-{task_id}",
            instructions=(
                f"You are working on claw-eval task: {task_id}. "
                f"Use the tools below to interact with mock services. "
                f"Each tool calls the corresponding HTTP endpoint automatically."
            ),
        )

        for tool_def in manager.tool_endpoints:
            name = tool_def["name"]
            desc = tool_def.get("description", f"Call {name}")
            url = tool_def.get("endpoint_url", "?")
            method = str(tool_def.get("endpoint_method") or "POST").upper()
            schema = tool_def.get("input_schema") or {}
            if not isinstance(schema, dict):
                schema = {}

            # Build properties dict for the tool decorator
            properties = schema.get("properties") or {}
            if not isinstance(properties, dict):
                properties = {}
            required = schema.get("required") or []
            if not isinstance(required, list):
                required = list(required)

            handler = build_tool_handler(call_mock, name, properties, required)
            handler.__doc__ = f"{desc}\n\nEndpoint: {method} {url}"

            # Register the tool
            mcp.tool(
                name=name,
                description=f"{desc} ({method} {url})",
            )(handler)

        print(f"[mcp-mock] MCP server running with {len(manager.tool_endpoints)} tools", file=sys.stderr)

        # Run MCP server (stdio transport)
        mcp.run()
    finally:
        # Cleanup on exit
        if audit_server:
            audit_server.stop()
        manager.stop_all()


if __name__ == "__main__":
    main()
