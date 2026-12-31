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

"""Unified tool injection layer for claw-eval tasks.

Registers per-task MCP servers and agent configs by writing directly to
``openclaw.json`` in a single atomic operation, then the caller restarts
the gateway once to pick up all changes.  This avoids the race condition
where ``openclaw mcp set`` CLI triggers an intermediate gateway restart
before agent configs are written.

Key conventions (from openclaw native MCP runtime):
  - MCP servers registered in config persist across gateway restarts
  - Tool names follow ``<serverKey>__<toolName>`` format
  - Agent uses ``tools.alsoAllow`` to make MCP tools visible (``tools.allow``
    cannot expose MCP tools — gateway limitation)
  - Agent uses ``tools.deny`` to block all built-in tools (exec, read, write,
    etc.) so agent CANNOT access host filesystem (anti-cheat isolation), plus
    the agent-memory plugin tools so the *model* CANNOT reach the host's
    persistent memory across tasks. ``tools.deny`` gates model-invoked calls
    only: the plugin's own ``before_prompt_build`` auto-recall and
    ``agent_end`` auto-capture hooks still read and write that store behind
    the deny list (see ``_DENY_MEMORY_PLUGIN_TOOLS`` and the "Host Memory
    Isolation" section of README.md)
  - ``tools.exec`` policy enables MCP tool execution through the bridge
  - No ``openclaw-mcp-adapter`` plugin needed

Usage:
    # Single task
    injector = ToolInjector(OPENCLAW_CONFIG)
    ctx = injector.configure(task_yaml, port_offset=0)
    # ... run agent ...
    injector.cleanup(ctx)

    # Batch tasks
    injector = ToolInjector(OPENCLAW_CONFIG)
    setup_info = injector.setup_parallel_workers(task_yamls, parallel)
    # ... run agents in parallel ...
    injector.cleanup_parallel(setup_info)
"""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
import stat
import subprocess
import traceback
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ._common import (OPENCLAW_CONFIG, _PYTHON, _agent_sessions_dir,
                       atomic_write_config, init_config_defaults,
                       load_config_for_update,
                       load_task_yaml, log,
                       mock_mcp_name, sandbox_mcp_name, task_agent_id,
                       validate_task_dir_name, validate_task_id)
from .sandbox_helpers import resolve_sandbox_image
from .skill_generator import cleanup_task_skill
from .task_endpoints import validate_tool_endpoints
from .worker_paths import (
    expand_worker_path,
    has_control_chars,
    resolve_openclaw_config_target,
    validate_file_path,
)

# Fixed sandbox tool names (from mcp_sandbox_tools.py)
_SANDBOX_TOOL_NAMES = ["Bash", "Read", "Write", "Edit", "Glob", "Grep",
                        "BrowserScreenshot", "ReadMedia", "Download"]

# Built-in gateway tools to deny — prevents agent from accessing host filesystem.
# These are the default tools openclaw exposes; blocking them forces the agent
# to use only the MCP-bridged sandbox tools (which route to the Docker container).
_DENY_BUILTIN_TOOLS = [
    "exec", "read", "write", "edit", "process", "browser", "canvas",
    "nodes", "cron", "sessions_list", "sessions_history", "sessions_send",
    "sessions_spawn", "sessions_yield", "subagents", "web_fetch",
    "session_status", "memory_get", "memory_search",
]

# ANOLISA agent-memory OpenClaw plugin tools to deny — keeps an eval agent's
# *model* off the host's persistent memory. Like the stock ``memory-core``
# entries in ``_DENY_BUILTIN_TOOLS``, these are plugin tools registered on the
# gateway by plain name rather than MCP tools, so the ``<serverKey>__*``
# wildcards from ``_build_deny_list`` never match them. The store behind them
# outlives the task, the run, and the gateway restart: without this deny an
# agent can recall what an earlier task recorded and leave answers behind for
# the next one. Both spellings stay denied — agent-memory 0.2.8 namespaces its
# read/search tools as ``anolisa_memory_*``, while 0.2.7 and older registered
# them as ``memory_get`` / ``memory_search``, names the built-in list already
# blocks together with the host ``memory-core`` tools of the same name.
#
# Scope limit, so this list is not over-trusted: ``tools.deny`` only gates
# calls the model makes. The same plugin registers two host-side hooks that
# reach the store without any tool call — ``before_prompt_build`` auto-recall
# (``adapters/agent-memory/openclaw/src/index.ts:118`` → ``callToolByName``
# at ``:159``, injected as ``prependContext`` at ``:230``) and ``agent_end``
# auto-capture (``:447`` → ``memory_observe`` at ``:511``). Neither has a
# config knob (the manifest's ``configSchema`` is binaryPath/userId/profile/
# maxReadBytes/maxWriteBytes/sessionId/sessionDir), so this runner cannot
# switch them off per task; full memory isolation needs a host without the
# plugin loaded. See "Host Memory Isolation" in README.md / README_zh.md.
_DENY_MEMORY_PLUGIN_TOOLS = [
    "anolisa_memory_search", "anolisa_memory_get",
    "memory_observe", "memory_get_context",
]

# Every host-side tool name an injected agent denies. Single source for
# ``build_agent_tools`` so the production and test paths cannot drift.
_DENY_HOST_TOOLS = [*_DENY_BUILTIN_TOOLS, *_DENY_MEMORY_PLUGIN_TOOLS]


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _ensure_dict(mapping: dict[str, Any], key: str) -> dict[str, Any]:
    existing = mapping.get(key)
    if isinstance(existing, dict):
        return existing
    fresh: dict[str, Any] = {}
    mapping[key] = fresh
    return fresh


def _coerce_max_concurrent(raw: object, floor: int, default_existing: int = 4) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        existing = raw
    else:
        existing = default_existing
    return max(floor, existing)


def _load_openclaw_config(config_path: str) -> dict[str, Any]:
    if not os.path.lexists(config_path):
        return {}
    if os.path.islink(config_path) and not os.path.exists(config_path):
        raise ValueError(f"config_path is a broken symlink: {config_path}")
    loaded = load_config_for_update(config_path)
    if not isinstance(loaded, dict):
        raise ValueError(
            f"Expected JSON object in OpenClaw config {config_path}, got {type(loaded).__name__}"
        )
    return loaded


def _is_claweval_agent_entry(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    agent_id = entry.get("id")
    return isinstance(agent_id, str) and agent_id.lower().startswith("claweval-")


def _matches_agent_id(entry: object, target_agent_id: str) -> bool:
    if not isinstance(entry, dict) or not isinstance(target_agent_id, str):
        return False
    agent_id = entry.get("id")
    return isinstance(agent_id, str) and agent_id.lower() == target_agent_id.lower()


def _extract_valid_task_id(task: dict[str, Any], task_yaml: str) -> str:
    raw_task_id = task.get("task_id")
    if not isinstance(raw_task_id, str) or not raw_task_id.strip():
        raise ValueError(f"Task YAML missing non-empty task_id: {task_yaml}")
    return validate_task_id(raw_task_id)


def _is_safe_claweval_agent_id(agent_id: object) -> bool:
    if not isinstance(agent_id, str):
        return False
    lowered = agent_id.lower()
    if lowered != agent_id.strip().lower():
        return False
    prefix = "claweval-"
    if not lowered.startswith(prefix):
        return False
    task_slug = lowered[len(prefix):]
    if not task_slug or task_slug != task_slug.strip():
        return False
    try:
        validate_task_dir_name(task_slug)
        validate_task_dir_name(lowered)
    except ValueError:
        return False
    return True


_MAX_SYMLINK_DEPTH = 40


@dataclass(frozen=True)
class _RetainedPath:
    resolved: Path
    traversed_links: frozenset[Path]
    required_paths: frozenset[Path]


def _is_junction(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        return bool(is_junction())
    mount_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
    if mount_tag is None:
        return False
    try:
        return getattr(path.lstat(), "st_reparse_tag", 0) == mount_tag
    except (OSError, ValueError):
        return False


def _is_path_link(path: Path, *, strict_errors: bool = False) -> bool:
    if path.is_symlink() or _is_junction(path):
        return True
    if strict_errors:
        try:
            path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return False
    return False


def _strip_windows_extended_prefix(path_str: str) -> str:
    if os.name == "nt" and path_str.startswith("\\\\?\\"):
        stripped = path_str[4:]
        if stripped.upper().startswith("UNC\\"):
            return "\\\\" + stripped[4:]
        return stripped
    return path_str


def _collect_retained_dependencies(raw_path: Path) -> tuple[frozenset[Path], frozenset[Path]]:
    if raw_path.is_absolute():
        current = Path(raw_path.anchor)
        queue: deque[str] = deque(raw_path.parts[1:])
    elif raw_path.root:
        base = Path.cwd()
        current = Path(base.drive + raw_path.root)
        queue = deque(raw_path.parts[1:])
    elif raw_path.drive:
        base = Path(os.path.abspath(raw_path.drive))
        current = Path(base.anchor)
        queue = deque((*base.parts[1:], *raw_path.parts[1:]))
    else:
        base = Path.cwd()
        current = Path(base.anchor)
        queue = deque((*base.parts[1:], *raw_path.parts))

    traversed_links: set[Path] = set()
    traversed_dirs: set[Path] = set()
    links_followed = 0

    while queue:
        part = queue.popleft()
        if not part or part == ".":
            continue
        if part == "..":
            traversed_dirs.add(current.resolve())
            current = current.parent
            continue

        candidate = current / part
        if _is_path_link(candidate, strict_errors=True):
            links_followed += 1
            if links_followed > _MAX_SYMLINK_DEPTH:
                raise RuntimeError(f"Symlink loop while resolving {raw_path}")
            traversed_links.add(current.resolve() / part)
            link_target = Path(_strip_windows_extended_prefix(os.readlink(candidate)))
            if link_target.anchor:
                if link_target.drive or not current.drive:
                    current = Path(link_target.anchor)
                else:
                    current = Path(current.drive + link_target.root)
                target_parts = link_target.parts[1:]
            else:
                target_parts = link_target.parts
            queue.extendleft(reversed(target_parts))
            continue

        current = candidate

    return frozenset(traversed_links), frozenset(traversed_dirs)


def _resolve_retained_path(preserve_session_file: str | Path | None) -> _RetainedPath | None:
    if preserve_session_file is None or preserve_session_file == "":
        return None
    raw_path = expand_worker_path(preserve_session_file, label="preserve_session_file")
    resolved = raw_path.resolve()
    traversed_links, traversed_dirs = _collect_retained_dependencies(raw_path)
    required_paths = frozenset((resolved, *traversed_links, *traversed_dirs))
    return _RetainedPath(
        resolved=resolved,
        traversed_links=traversed_links,
        required_paths=required_paths,
    )


def _contains_retained_path(target: Path, retained: _RetainedPath | None) -> bool:
    if retained is None:
        return False
    if _is_path_link(target, strict_errors=True):
        target_entry = target.parent.resolve() / target.name
        return target_entry in retained.traversed_links
    target_resolved = target.resolve()
    return any(path.is_relative_to(target_resolved) for path in retained.required_paths)


def _remove_owned_dir_or_link(
    target: Path,
    allowed_parent: Path,
    *,
    unlink_links: bool = True,
) -> None:
    if _is_path_link(allowed_parent, strict_errors=True):
        return
    if target == allowed_parent or target.parent != allowed_parent or target.name in ("", ".", ".."):
        return
    if _is_path_link(target, strict_errors=True):
        if not unlink_links:
            log(f"[cleanup] skipping unowned directory link: {target}")
            return
        if target.is_symlink():
            target.unlink(missing_ok=True)
        elif _is_junction(target):
            try:
                target.rmdir()
            except FileNotFoundError:
                pass
        return
    if target.is_dir():
        resolved_parent = allowed_parent.resolve()
        if target.resolve().parent != resolved_parent:
            return
        shutil.rmtree(target)


def build_agent_tools(
    mock_mcp_name: str | None = None,
    mock_tool_names: list[str] | None = None,
    sandbox_mcp_name: str | None = None,
    extra_deny: list[str] | None = None,
    allowed: list[str] | None = None,
) -> dict:
    """Build the complete agent ``tools`` dict (allow + deny + exec policy).

    Stateless, shared helper used by both production injection code and tests
    so the agent configuration cannot drift between them.

    ``deny`` always starts from ``_DENY_HOST_TOOLS`` (gateway built-ins plus
    the agent-memory plugin tools) before ``extra_deny`` is appended.

    Args:
        mock_mcp_name: Mock MCP server key (for building the allow list).
        mock_tool_names: Mock tool names exposed by the task.
        sandbox_mcp_name: Sandbox MCP server key (for building the allow list).
        extra_deny: Additional deny entries (e.g. cross-task ``<serverKey>__*``
            wildcards). Appended after the built-in deny list.
        allowed: Pre-built ``serverKey__toolName`` allow entries. If provided,
            it is used directly instead of calling ``_build_allowlist`` with the
            ``mock_*`` / ``sandbox_*`` arguments.

    Returns:
        ``{"allow": [...], "deny": [...], "exec": {...}}`` ready to drop into an
        agent's ``tools`` config.
    """
    if allowed is None:
        allowed = ToolInjector._build_allowlist(
            mock_mcp_name, mock_tool_names, sandbox_mcp_name,
        )
    deny = list(_DENY_HOST_TOOLS)
    if extra_deny:
        deny.extend(extra_deny)
    return {
        "allow": _dedupe_preserve_order(["exec", *allowed]),
        "deny": _dedupe_preserve_order(deny),
        "exec": {
            "security": "full",
            "ask": "off",
        },
    }


def resolve_openclaw_state_dir(config_path: str | Path | None = None) -> Path:
    """Resolve the OpenClaw state directory.

    Uses the parent directory of *config_path* when provided, otherwise the
    parent directory of ``OPENCLAW_CONFIG`` when set, falling back to
    ``~/.openclaw`` when neither is specified.
    """
    return resolve_openclaw_config_target(config_path, label="config_path").parent


def _openclaw_cli_env(config_path: str | Path | None = None) -> dict[str, str]:
    """Return a child environment pinned to the resolved OpenClaw config and state dir."""
    resolved_config = resolve_openclaw_config_target(config_path, label="config_path")
    abs_config = os.path.abspath(resolved_config)
    env = os.environ.copy()
    env.pop("OPENCLAW_HOME", None)
    env.pop("OPENCLAW_PROFILE", None)
    env["OPENCLAW_CONFIG"] = abs_config
    env["OPENCLAW_CONFIG_PATH"] = abs_config
    env["OPENCLAW_STATE_DIR"] = os.path.dirname(abs_config)
    return env


_PORT_STRIDE = 50
_SANDBOX_BASE_PORT = 20000
_MIN_TCP_PORT = 1
_MAX_TCP_PORT = 65535


def _validate_port_offset(port_offset: object) -> int:
    """Validate a non-negative integer TCP port offset."""
    if isinstance(port_offset, bool) or not isinstance(port_offset, int) or port_offset < 0:
        raise ValueError(f"port_offset must be a non-negative integer, got {port_offset!r}")
    max_offset = _MAX_TCP_PORT - _MIN_TCP_PORT
    if port_offset > max_offset:
        raise ValueError(f"port_offset {port_offset} exceeds maximum TCP offset {max_offset}")
    return port_offset


def _validate_sandbox_url(sandbox_url: object) -> str | None:
    """Validate an optional HTTP(S) sandbox URL before persisting to MCP args."""
    if sandbox_url is None:
        return None
    if not isinstance(sandbox_url, str):
        raise ValueError(f"sandbox_url must be a string or None, got {type(sandbox_url).__name__}")
    if not sandbox_url or has_control_chars(sandbox_url) or any(ch.isspace() for ch in sandbox_url):
        raise ValueError(
            f"sandbox_url must not be empty or contain control/whitespace chars: {sandbox_url!r}"
        )
    if "?" in sandbox_url or "#" in sandbox_url:
        raise ValueError(f"sandbox_url must not contain query or fragment: {sandbox_url!r}")
    try:
        parts = urlsplit(sandbox_url)
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"Invalid sandbox_url {sandbox_url!r}: {exc}") from exc
    if parts.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"sandbox_url must use http or https scheme: {sandbox_url!r}")
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"sandbox_url must not contain userinfo credentials: {sandbox_url!r}")
    if not parts.netloc or not parts.hostname or "\\" in parts.netloc or parts.netloc.endswith(":"):
        raise ValueError(f"sandbox_url must include a valid host and port: {sandbox_url!r}")
    if parts.netloc.startswith("["):
        try:
            ipaddress.IPv6Address(parts.hostname)
        except ValueError as exc:
            raise ValueError(f"Invalid IPv6 host in sandbox_url {sandbox_url!r}: {exc}") from exc
    if port is not None and not (_MIN_TCP_PORT <= port <= _MAX_TCP_PORT):
        raise ValueError(
            f"sandbox_url port {port} is outside {_MIN_TCP_PORT}..{_MAX_TCP_PORT}: {sandbox_url!r}"
        )
    return sandbox_url


def _collect_shifted_mock_ports(
    task: dict[str, Any], task_yaml: str, port_offset: int
) -> list[tuple[int, str]]:
    """Validate task mock service ports/endpoints and return shifted ports."""
    validate_tool_endpoints(task, source=task_yaml)
    services = task.get("services")
    if services is None:
        return []
    if not isinstance(services, list):
        raise ValueError(
            f"Task YAML 'services' must be a list ({task_yaml}), got {type(services).__name__}"
        )
    shifted_ports: list[tuple[int, str]] = []
    for index, svc in enumerate(services):
        if not isinstance(svc, dict) or "port" not in svc or svc["port"] is None:
            continue
        raw_name = svc.get("name")
        service_name = (
            raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else f"services[{index}]"
        )
        raw_port = svc["port"]
        if isinstance(raw_port, bool) or not isinstance(raw_port, int):
            raise ValueError(
                f"Mock service {service_name!r} in {task_yaml} requires integer 'port', got {raw_port!r}"
            )
        if not (_MIN_TCP_PORT <= raw_port <= _MAX_TCP_PORT):
            raise ValueError(
                f"Mock service {service_name!r} in {task_yaml} base port {raw_port} is outside 1..65535"
            )
        shifted = raw_port + port_offset
        if not (_MIN_TCP_PORT <= shifted <= _MAX_TCP_PORT):
            raise ValueError(
                f"Mock service {service_name!r} in {task_yaml} shifted port {shifted} "
                f"(base {raw_port} + offset {port_offset}) is outside 1..65535"
            )
        shifted_ports.append((shifted, service_name))
    return shifted_ports


def _claim_tcp_port(port_owners: dict[int, str], port: int, owner: str) -> None:
    if port in port_owners:
        raise ValueError(f"Port collision on {port} between {port_owners[port]} and {owner}")
    port_owners[port] = owner


def _close_sandbox_runner(runner: object, task_id: str) -> None:
    """Best-effort close of a SandboxRunner (or its Docker client) during rollback."""
    targets = [(runner, "")] + [
        (getattr(runner, attr, None), f".{attr}")
        for attr in ("_client", "client", "_docker_client", "docker_client")
    ]
    for target, suffix in targets:
        close = getattr(target, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:
                log(f"[tool-injector] rollback close SandboxRunner({task_id}){suffix} failed: {exc}")
            return


@dataclass
class ToolInjectionContext:
    """Tracks resources created during tool injection for cleanup."""
    task_id: str
    agent_id: str
    port_offset: int = 0
    mcp_name: str | None = None
    sandbox_url: str | None = None
    sandbox_mcp_name: str | None = None
    config_path: str | None = None


class ToolInjector:
    """Tool injector that registers per-task MCP servers in openclaw config.

    Args:
        config_path: Path to openclaw.json config file.
    """

    def __init__(self, config_path: str | Path | None = None, **kwargs):
        self.config_path = str(
            resolve_openclaw_config_target(config_path, label="config_path")
        )

    def _state_dir(self) -> Path:
        """Return the OpenClaw state directory for this injector's config."""
        return resolve_openclaw_state_dir(self.config_path)

    def _cli_env(self) -> dict[str, str]:
        """Return a child environment pinned to this injector's OpenClaw config."""
        return _openclaw_cli_env(self.config_path)

    def configure(
        self,
        task_yaml: str,
        port_offset: int = 0,
        sandbox_url: str | None = None,
    ) -> ToolInjectionContext:
        """Register tools into openclaw config.

        Writes MCP servers and agent config directly to openclaw.json in a
        single atomic write, avoiding CLI-triggered gateway restarts.

        Args:
            task_yaml: Path to the task's task.yaml file.
            port_offset: Port offset for MCP server (used in batch mode).
            sandbox_url: If provided, also registers sandbox MCP server.

        Returns:
            ToolInjectionContext describing the injected resources.
        """
        port_offset = _validate_port_offset(port_offset)
        sandbox_url = _validate_sandbox_url(sandbox_url)
        normalized_yaml = str(
            validate_file_path(task_yaml, label="task_yaml", must_exist=True)
        )
        task = load_task_yaml(normalized_yaml)
        if not isinstance(task, dict):
            raise ValueError(f"Task YAML must be a mapping: {normalized_yaml}")
        task_id = _extract_valid_task_id(task, normalized_yaml)
        _collect_shifted_mock_ports(task, normalized_yaml, port_offset)
        abs_task_yaml = os.path.abspath(normalized_yaml)
        agent_id = task_agent_id(task_id)
        mcp_name = mock_mcp_name(task_id)
        sandbox_mcp = None

        # Refuse an unusable config before the CLI creates anything.
        _load_openclaw_config(self.config_path)

        # Step 1: Create agent via CLI (best-effort; config is written directly below)
        workspace = self._state_dir() / f"workspace-{agent_id.lower()}"
        try:
            subprocess.run([
                "openclaw", "agents", "add", agent_id,
                "--workspace", str(workspace),
                "--non-interactive",
            ], capture_output=True, timeout=15, env=self._cli_env())
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"[tool-injector] openclaw agents add {agent_id} skipped: {exc}")

        # Step 2: Collect MCP server configs
        init_config_defaults(self.config_path)
        mcp_servers: dict[str, dict] = {}
        mcp_servers[mcp_name] = {
            "command": _PYTHON,
            "args": [
                "-m", "ce_runner.mcp_mock_services",
                "--task-yaml", abs_task_yaml,
                "--mcp-only",
                "--no-start-services",
                "--port-offset", str(port_offset),
            ],
        }

        if sandbox_url is not None:
            sandbox_mcp = sandbox_mcp_name(task_id)
            mcp_servers[sandbox_mcp] = {
                "command": _PYTHON,
                "args": [
                    "-m", "ce_runner.mcp_sandbox_tools",
                    "--sandbox-url", sandbox_url,
                    "--task-yaml", abs_task_yaml,
                ],
            }

        # Step 3: Build tools.alsoAllow with serverKey__toolName format
        mock_tool_names = self._extract_mock_tool_names(task)
        allowed = self._build_allowlist(
            mcp_name, mock_tool_names, sandbox_mcp,
        )

        # Step 4: Load config once after defaults and derive cross-server deny
        # wildcards directly from that snapshot before the single atomic write.
        config = _load_openclaw_config(self.config_path)
        task_mcp_names = {mcp_name}
        if sandbox_mcp:
            task_mcp_names.add(sandbox_mcp)
        extra_deny = self._build_deny_list(task_mcp_names, config=config)

        # Step 5: Single atomic write — MCP servers + agent config
        mcp_section = _ensure_dict(config, "mcp")
        servers = _ensure_dict(mcp_section, "servers")
        servers.update(mcp_servers)

        agents_section = _ensure_dict(config, "agents")
        raw_agents_list = agents_section.get("list")
        agents_list = raw_agents_list if isinstance(raw_agents_list, list) else []
        agents_list = [a for a in agents_list if not _is_claweval_agent_entry(a)]
        agents_list.append({
            "id": agent_id,
            "name": agent_id,
            "tools": build_agent_tools(allowed=allowed, extra_deny=extra_deny),
        })
        agents_section["list"] = agents_list

        defaults = _ensure_dict(agents_section, "defaults")
        defaults["maxConcurrent"] = _coerce_max_concurrent(
            defaults.get("maxConcurrent"), floor=4
        )

        atomic_write_config(self.config_path, config)

        return ToolInjectionContext(
            task_id=task_id,
            agent_id=agent_id,
            port_offset=port_offset,
            mcp_name=mcp_name,
            sandbox_url=sandbox_url,
            sandbox_mcp_name=sandbox_mcp,
            config_path=self.config_path,
        )

    def cleanup(
        self,
        context: ToolInjectionContext,
        skip_dirs: bool = False,
        *,
        preserve_session_file: str | None = None,
    ):
        """Clean up injected configuration and generated files.

        Config mutations are done via direct JSON manipulation + atomic write,
        bypassing openclaw's ``writeConfigFile`` size-drop gate.

        Args:
            context: The ToolInjectionContext returned by configure().
            skip_dirs: If True, skip removing agent directories from disk
                (useful for debugging to keep session artifacts).
            preserve_session_file: Optional path to an unarchived session
                transcript whose containing directory must not be removed.
        """
        try:
            config = _load_openclaw_config(self.config_path)

            # Remove MCP servers from config
            mcp_section = config.get("mcp")
            servers = mcp_section.get("servers") if isinstance(mcp_section, dict) else None
            if isinstance(servers, dict):
                for name in (context.mcp_name, context.sandbox_mcp_name):
                    if name and name in servers:
                        del servers[name]

            # Remove agent from config
            agents_section = _ensure_dict(config, "agents")
            raw_agents_list = agents_section.get("list")
            agents_list = raw_agents_list if isinstance(raw_agents_list, list) else []
            agents_section["list"] = [
                a for a in agents_list
                if not _matches_agent_id(a, context.agent_id)
            ]

            atomic_write_config(self.config_path, config)

            # Clean up generated files
            try:
                cleanup_task_skill(context.task_id, config_path=self.config_path)
            except TypeError:
                try:
                    cleanup_task_skill(context.task_id)
                except OSError:
                    pass
            except OSError:
                pass

            if not skip_dirs:
                state_dir = self._state_dir()
                if not _is_path_link(state_dir) and _is_safe_claweval_agent_id(context.agent_id):
                    try:
                        retained = _resolve_retained_path(preserve_session_file)
                    except (OSError, RuntimeError, TypeError, ValueError) as exc:
                        log(
                            "[cleanup] skipping directory cleanup: "
                            f"failed to resolve preserve_session_file "
                            f"{preserve_session_file!r}: {exc}"
                        )
                    else:
                        agent_slug = context.agent_id.lower()
                        agents_root = state_dir / "agents"
                        for target, allowed_parent in (
                            (agents_root / agent_slug, agents_root),
                            (state_dir / f"workspace-{agent_slug}", state_dir),
                        ):
                            try:
                                if _contains_retained_path(target, retained):
                                    continue
                            except (OSError, RuntimeError, ValueError) as exc:
                                log(
                                    f"[cleanup] skipping directory cleanup for {target}: "
                                    f"failed to verify retained path: {exc}"
                                )
                                continue
                            try:
                                _remove_owned_dir_or_link(target, allowed_parent)
                            except OSError as exc:
                                log(f"[cleanup] rmtree {target} failed: {exc}")

        except Exception as exc:
            log(f"[cleanup] failed for {context.task_id}: {exc}")

    def setup_parallel_workers(
        self,
        task_yamls: list[str],
        parallel: int,
        sandbox_image: str | None = None,
    ) -> dict:
        """Pre-register tools for parallel batch execution.

        Creates one ToolInjectionContext per task and configures the openclaw
        config with all agents and MCP servers. Every task gets a sandbox
        container slot (always-sandbox mode); the container itself is started
        per-trial in batch_runner._execute_one to ensure file-system isolation.

        Args:
            task_yamls: List of task.yaml paths.
            parallel: Number of parallel workers.
            sandbox_image: Docker image for sandbox containers.

        Returns:
            Setup dict with task_slots and parallel count.
        """
        if not isinstance(parallel, int) or isinstance(parallel, bool) or parallel < 1:
            raise ValueError(f"parallel must be a positive integer, got {parallel!r}")
        resolved_image = resolve_sandbox_image(sandbox_image)
        validated_yamls = [
            (
                task_yaml,
                str(validate_file_path(task_yaml, label="task_yaml", must_exist=True)),
            )
            for task_yaml in task_yamls
        ]

        # Refuse an unusable config before loading tasks or running configure_openclaw.py.
        _load_openclaw_config(self.config_path)

        task_slots = {}
        contexts = {}
        mcp_servers: dict[str, dict] = {}
        loaded_tasks: dict[str, dict] = {}
        seen_task_ids: set[str] = set()
        seen_worker_ids: dict[str, str] = {}
        seen_mcp_keys: dict[str, str] = {}
        port_owners: dict[int, str] = {}
        planned_slots: list[tuple[str, str, str, str, str, int, str, str, int]] = []

        # Validate all task IDs, MCP keys, and shifted TCP ports before constructing
        # any SandboxRunner or touching openclaw.json.
        for idx, (task_yaml, normalized_yaml) in enumerate(validated_yamls):
            task = load_task_yaml(normalized_yaml)
            if not isinstance(task, dict):
                raise ValueError(f"Task YAML must be a mapping: {normalized_yaml}")
            task_id = _extract_valid_task_id(task, normalized_yaml)
            if task_id in seen_task_ids:
                raise ValueError(f"Duplicate task_id in parallel setup: {task_id}")
            seen_task_ids.add(task_id)
            agent_id = task_agent_id(task_id)
            if agent_id in seen_worker_ids:
                raise ValueError(
                    f"Duplicate ClawEval worker ID {agent_id!r} in parallel setup: "
                    f"{seen_worker_ids[agent_id]} and {task_yaml}"
                )
            seen_worker_ids[agent_id] = task_yaml
            loaded_tasks[task_yaml] = task

            abs_task_yaml = os.path.abspath(normalized_yaml)
            port_offset = _validate_port_offset(idx * _PORT_STRIDE)
            sandbox_host_port = _SANDBOX_BASE_PORT + idx * _PORT_STRIDE
            if not (_MIN_TCP_PORT <= sandbox_host_port <= _MAX_TCP_PORT):
                raise ValueError(
                    f"Sandbox host port {sandbox_host_port} for task {task_id!r} "
                    f"(slot {idx}) is outside 1..65535"
                )
            _claim_tcp_port(port_owners, sandbox_host_port, f"task {task_id!r} sandbox (slot {idx})")
            for shifted_port, svc_name in _collect_shifted_mock_ports(task, normalized_yaml, port_offset):
                _claim_tcp_port(
                    port_owners, shifted_port, f"task {task_id!r} mock service {svc_name!r} (slot {idx})"
                )

            mock_name = mock_mcp_name(task_id)
            sandbox_mcp = sandbox_mcp_name(task_id)
            for mcp_key in (mock_name, sandbox_mcp):
                normalized_key = mcp_key.lower()
                if normalized_key in seen_mcp_keys:
                    raise ValueError(
                        f"Duplicate effective MCP server key {mcp_key!r} in parallel setup: "
                        f"{seen_mcp_keys[normalized_key]} and {task_yaml}"
                    )
                seen_mcp_keys[normalized_key] = task_yaml

            planned_slots.append((
                task_yaml, normalized_yaml, abs_task_yaml, task_id, agent_id,
                port_offset, mock_name, sandbox_mcp, sandbox_host_port,
            ))

        created_runners: list[tuple[str, Any]] = []
        try:
            for (
                task_yaml, normalized_yaml, abs_task_yaml, task_id, agent_id,
                port_offset, mock_name, sandbox_mcp, sandbox_host_port,
            ) in planned_slots:
                sandbox_url = f"http://localhost:{sandbox_host_port}"
                mcp_servers[mock_name] = {
                    "command": _PYTHON,
                    "args": [
                        "-m", "ce_runner.mcp_mock_services",
                        "--task-yaml", abs_task_yaml,
                        "--mcp-only",
                        "--no-start-services",
                        "--port-offset", str(port_offset),
                    ],
                }

                # Every task gets a sandbox container slot.
                # Container is NOT started here — it will be created per-trial in
                # _execute_one to ensure file-system isolation between trials.
                from claw_eval.config import SandboxConfig
                from claw_eval.models.task import TaskDefinition
                from claw_eval.runner.sandbox_runner import SandboxRunner

                task_def = TaskDefinition.from_yaml(normalized_yaml)
                runner = SandboxRunner(SandboxConfig(image=resolved_image))
                created_runners.append((task_id, runner))

                mcp_servers[sandbox_mcp] = {
                    "command": _PYTHON,
                    "args": [
                        "-m", "ce_runner.mcp_sandbox_tools",
                        "--sandbox-url", sandbox_url,
                        "--task-yaml", abs_task_yaml,
                    ],
                }
                task_slots[task_yaml] = {
                    "task_id": task_id,
                    "port_offset": port_offset,
                    "mock_mcp_name": mock_name,
                    "sandbox_mcp_name": sandbox_mcp,
                    "sandbox_handle": None,  # deferred to per-trial
                    "sandbox_url": sandbox_url,
                    "sandbox_host_port": sandbox_host_port,
                    "sandbox_runner": runner,
                    "task_def": task_def,
                    "sandbox_image": resolved_image,
                    "agent_id": agent_id,
                }

            # Apply defaults after validating config and task YAMLs, then reload before
            # merging MCP servers and agents into a single atomic config write.
            init_config_defaults(self.config_path)
            config = _load_openclaw_config(self.config_path)

            mcp_section = _ensure_dict(config, "mcp")
            servers = _ensure_dict(mcp_section, "servers")
            servers.update(mcp_servers)

            agents_section = _ensure_dict(config, "agents")
            raw_agents_list = agents_section.get("list")
            agents_list = raw_agents_list if isinstance(raw_agents_list, list) else []
            agents_list = [a for a in agents_list if not _is_claweval_agent_entry(a)]

            # Collect all claw-eval MCP server names for cross-task deny
            all_claw_eval_mcp = set()
            for slot in task_slots.values():
                all_claw_eval_mcp.add(slot["mock_mcp_name"])
                if slot["sandbox_mcp_name"]:
                    all_claw_eval_mcp.add(slot["sandbox_mcp_name"])

            # Find pre-existing non-claw-eval MCP servers
            other_mcp_servers = {
                server_key
                for server_key in servers
                if isinstance(server_key, str) and server_key and server_key not in all_claw_eval_mcp
            }

            for task_yaml, slot in task_slots.items():
                agent_id = slot["agent_id"]
                task = loaded_tasks[task_yaml]
                mock_tool_names = self._extract_mock_tool_names(task)
                allowed = self._build_allowlist(
                    slot["mock_mcp_name"], mock_tool_names,
                    slot["sandbox_mcp_name"],
                )

                # Per-task deny: built-ins + other tasks' MCP + non-claw-eval MCP
                this_task_mcp = {slot["mock_mcp_name"]}
                if slot["sandbox_mcp_name"]:
                    this_task_mcp.add(slot["sandbox_mcp_name"])
                extra_deny = [
                    f"{key}__*"
                    for key in sorted((all_claw_eval_mcp - this_task_mcp) | other_mcp_servers)
                ]

                agent_entry = {
                    "id": agent_id,
                    "name": agent_id,
                    "tools": build_agent_tools(allowed=allowed, extra_deny=extra_deny),
                }
                agents_list.append(agent_entry)
                slot["agent_id"] = agent_id

            agents_section["list"] = agents_list
            defaults = _ensure_dict(agents_section, "defaults")
            defaults["maxConcurrent"] = _coerce_max_concurrent(
                defaults.get("maxConcurrent"), floor=parallel, default_existing=4
            )

            atomic_write_config(self.config_path, config)
        except BaseException:
            for created_task_id, created_runner in reversed(created_runners):
                _close_sandbox_runner(created_runner, created_task_id)
            raise

        return {
            "task_slots": task_slots,
            "parallel": parallel,
            "contexts": contexts,
            "mode": "mcp_server",
        }

    def cleanup_parallel(self, setup_info: dict, skip_dirs: bool = False):
        """Clean up parallel worker configuration.

        Args:
            setup_info: The dict returned by setup_parallel_workers().
            skip_dirs: If True, skip removing agent directories from disk.

        Robustness notes:
        - Each per-task cleanup step is wrapped in its own try/except so that
          a single task's failure does not abort cleanup for the others.
        - Exceptions are logged (not silently swallowed) to aid diagnosis.
        - A final fallback sweep deletes any orphan ``workspace-claweval-*``
          directories and ``mcporter/claw-eval-*.json`` files left behind.
        """
        raw_slots = setup_info.get("task_slots") if isinstance(setup_info, dict) else None
        task_slots = raw_slots if isinstance(raw_slots, dict) else {}

        # Stop sandbox containers
        for task_yaml, slot in task_slots.items():
            if not isinstance(slot, dict):
                continue
            handle = slot.get("sandbox_handle")
            runner = slot.get("sandbox_runner")
            if handle and runner:
                try:
                    if runner.stop_container(handle) is False:
                        log(f"[cleanup] stop_container failed for {slot.get('task_id')}")
                except Exception as exc:
                    log(f"[cleanup] stop_container failed for {slot.get('task_id')}: {exc}")

        # Clean config: batch all mutations in memory + single atomic write.
        # This bypasses openclaw's writeConfigFile size-drop gate which rejects
        # writes that shrink the config by >50% (common when removing agents
        # with large tool allow/deny lists).
        try:
            config = _load_openclaw_config(self.config_path)

            # Remove ce-runner MCP servers (ce-mock-*, ce-sb-*, claw-eval-*)
            mcp_section = config.get("mcp")
            servers = mcp_section.get("servers") if isinstance(mcp_section, dict) else None
            if isinstance(servers, dict):
                for key in list(servers.keys()):
                    if isinstance(key, str) and (
                        key.startswith("ce-mock-")
                        or key.startswith("ce-sb-")
                        or key.startswith("claw-eval-")
                    ):
                        del servers[key]

            # Remove all claweval-* agents
            agents_section = _ensure_dict(config, "agents")
            raw_agents_list = agents_section.get("list")
            agents_list = raw_agents_list if isinstance(raw_agents_list, list) else []
            agents_section["list"] = [
                a for a in agents_list if not _is_claweval_agent_entry(a)
            ]

            # Restore tools profile without discarding other user tools settings
            tools_section = _ensure_dict(config, "tools")
            tools_section["profile"] = "coding"

            atomic_write_config(self.config_path, config)
        except Exception as exc:
            log(f"[cleanup] config rewrite failed: {exc}\n{traceback.format_exc()}")

        # Per-task cleanup: skills + directories (no CLI calls needed)
        state_dir = self._state_dir()
        for task_yaml, slot in task_slots.items():
            if not isinstance(slot, dict):
                continue
            task_id = slot.get("task_id")
            agent_id = slot.get("agent_id")
            if not task_id or not agent_id:
                continue

            try:
                try:
                    cleanup_task_skill(task_id, config_path=self.config_path)
                except TypeError:
                    cleanup_task_skill(task_id)
            except Exception as exc:
                log(f"[cleanup] cleanup_task_skill({task_id}) failed: {exc}")

            if not skip_dirs and not state_dir.is_symlink() and _is_safe_claweval_agent_id(agent_id):
                agent_slug = agent_id.lower()
                agents_root = state_dir / "agents"
                for target, allowed_parent in (
                    (agents_root / agent_slug, agents_root),
                    (state_dir / f"workspace-{agent_slug}", state_dir),
                ):
                    try:
                        _remove_owned_dir_or_link(target, allowed_parent)
                    except Exception as exc:
                        log(f"[cleanup] rmtree {target} failed: {exc}")

        # Fallback sweep: remove any orphan claweval artifacts that earlier
        # runs may have left behind (e.g. crashes, SIGKILL, partial cleanup).
        # Agent/workspace directories follow skip_dirs retention, while stale
        # mcporter task configs are always swept.
        if not state_dir.is_symlink():
            if not skip_dirs:
                try:
                    openclaw_dir = state_dir
                    for d in openclaw_dir.glob("workspace-claweval-*"):
                        try:
                            _remove_owned_dir_or_link(d, openclaw_dir)
                        except Exception as exc:
                            log(f"[cleanup] orphan sweep: failed to remove {d}: {exc}")
                    agents_dir = openclaw_dir / "agents"
                    if agents_dir.is_dir() and not agents_dir.is_symlink():
                        for d in agents_dir.glob("claweval-*"):
                            try:
                                _remove_owned_dir_or_link(d, agents_dir)
                            except Exception as exc:
                                log(f"[cleanup] orphan sweep: failed to remove {d}: {exc}")
                except Exception as exc:
                    log(f"[cleanup] orphan sweep failed: {exc}")
            try:
                mcporter_dir = state_dir / "mcporter"
                if mcporter_dir.is_dir() and not mcporter_dir.is_symlink():
                    for f in mcporter_dir.glob("claw-eval-*.json"):
                        try:
                            if f.is_symlink() or f.is_file():
                                f.unlink(missing_ok=True)
                        except Exception:
                            pass
            except Exception as exc:
                log(f"[cleanup] mcporter orphan sweep failed: {exc}")

    @staticmethod
    def _extract_mock_tool_names(task: dict) -> list[str]:
        """Extract tool names from task.yaml ``tools`` field."""
        if not isinstance(task, dict):
            return []
        raw_tools = task.get("tools")
        if not isinstance(raw_tools, list):
            return []
        names: list[str] = []
        seen: set[str] = set()
        for entry in raw_tools:
            if isinstance(entry, dict):
                raw_name = entry.get("name")
            elif isinstance(entry, str):
                raw_name = entry
            else:
                continue
            if not isinstance(raw_name, str):
                continue
            cleaned = raw_name.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                names.append(cleaned)
        return names

    @staticmethod
    def _build_allowlist(
        mock_mcp_name: str | None = None,
        mock_tool_names: list[str] | None = None,
        sandbox_mcp_name: str | None = None,
    ) -> list[str]:
        """Build MCP tool entries for ``tools.allow`` in ``serverKey__toolName`` format.

        The openclaw native MCP runtime requires explicit tool names
        in the format ``<serverKey>__<toolName>`` (double underscore).
        Wildcards like ``mcp:server:*`` do NOT work.

        These entries are merged into ``tools.allow`` alongside ``exec``.
        Anti-cheat isolation is achieved via ``tools.deny`` (see caller).
        """
        allowed: list[str] = []
        if mock_mcp_name and mock_tool_names:
            for name in mock_tool_names:
                allowed.append(f"{mock_mcp_name}__{name}")
        if sandbox_mcp_name:
            for name in _SANDBOX_TOOL_NAMES:
                allowed.append(f"{sandbox_mcp_name}__{name}")
        return allowed

    def _build_deny_list(
        self,
        task_mcp_names: set[str],
        *,
        config: dict[str, Any] | None = None,
    ) -> list[str]:
        """Build the *extra* deny entries: other MCP servers' tools.

        Returns ``<serverKey>__*`` wildcard entries for every pre-existing MCP
        server that does NOT belong to this task, preventing cross-task or
        cross-server leakage. Built-in gateway tool denies are NOT included
        here — they are added by :func:`build_agent_tools` so the assembly
        stays in one place. The returned list is meant to be passed as
        ``extra_deny`` to :func:`build_agent_tools`.

        When *config* is supplied, entries are computed directly from that
        already-loaded mapping without re-reading ``openclaw.json`` from disk.
        When *config* is ``None``, the method falls back to reading
        ``self.config_path`` defensively for direct callers.

        Since we cannot enumerate tools without starting the MCP server, we
        deny using the ``<serverKey>__*`` wildcard pattern. If the gateway
        doesn't support wildcards in deny, the non-claw-eval MCP tools will
        still be visible but pose minimal risk (they can't access answers).
        """
        if config is None:
            try:
                config = _load_openclaw_config(self.config_path)
            except Exception:
                return []
        elif not isinstance(config, dict):
            return []

        deny: list[str] = []
        mcp_section = config.get("mcp")
        servers = mcp_section.get("servers") if isinstance(mcp_section, dict) else None
        if isinstance(servers, dict):
            for server_key in servers:
                if (
                    isinstance(server_key, str)
                    and server_key
                    and server_key not in task_mcp_names
                ):
                    deny.append(f"{server_key}__*")
        return deny

    @staticmethod
    def _register_mcp_cli(
        name: str,
        config: dict,
        config_path: str | Path | None = None,
    ):
        """Register MCP server via ``openclaw mcp set`` CLI (persisted)."""
        r = subprocess.run(
            ["openclaw", "mcp", "set", name, json.dumps(config)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=15,
            env=_openclaw_cli_env(config_path),
        )
        if r.returncode != 0:
            log(f"[tool-injector] openclaw mcp set {name} failed: {r.stderr}")

    @staticmethod
    def _unregister_mcp_cli(
        name: str,
        config_path: str | Path | None = None,
    ):
        """Remove MCP server via ``openclaw mcp unset`` CLI."""
        subprocess.run(
            ["openclaw", "mcp", "unset", name],
            capture_output=True, timeout=10,
            env=_openclaw_cli_env(config_path),
        )
