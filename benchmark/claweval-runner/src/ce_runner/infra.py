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

"""Infrastructure helpers: gateway, mock services, agent config, cleanup."""

from __future__ import annotations

from dataclasses import dataclass
import glob
import json
import os
import re
import shlex
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx

from ._common import (OPENCLAW_CONFIG, RESET_PATHS, _PYTHON,
                       atomic_write_config, load_config_for_update, load_task_yaml, log)
from .parallel import (reset_services_with_offset,
                       start_mock_services_with_offset)
from .skill_generator import (
    _expand_openclaw_path,
    _has_available_home,
    _has_control_chars,
    _validate_config_target,
    cleanup_task_skill,
)
from .tool_injector import (
    ToolInjector,
    _contains_retained_path,
    _ensure_dict,
    _is_claweval_agent_entry,
    _is_path_link,
    _is_safe_claweval_agent_id,
    _remove_owned_dir_or_link,
    _resolve_retained_path,
)

_INITIAL_OPENCLAW_CONFIG = OPENCLAW_CONFIG


def _resolve_config_path(
    config_path: str | Path | None = None,
    context: Any = None,
) -> str:
    """Resolve the target OpenClaw config path.

    Precedence:
    1. Explicit *config_path* argument
    2. ``context.config_path`` when present on *context*
    3. Overridden module-level ``OPENCLAW_CONFIG``
    4. ``OPENCLAW_CONFIG`` environment variable
    5. Default ``~/.openclaw/openclaw.json``
    """
    if config_path is not None:
        return str(_expand_openclaw_path(config_path, label="config_path"))
    ctx_config = getattr(context, "config_path", None) if context is not None else None
    if ctx_config is not None:
        return str(_expand_openclaw_path(ctx_config, label="context.config_path"))
    if OPENCLAW_CONFIG != _INITIAL_OPENCLAW_CONFIG:
        if OPENCLAW_CONFIG is None:
            raise ValueError("OPENCLAW_CONFIG must not be empty")
        return str(_expand_openclaw_path(OPENCLAW_CONFIG, label="OPENCLAW_CONFIG"))
    raw_env = os.environ.get("OPENCLAW_CONFIG")
    if raw_env is not None:
        if _has_control_chars(raw_env):
            raise ValueError("OPENCLAW_CONFIG must not contain control characters")
        if raw_env.strip():
            return str(_expand_openclaw_path(raw_env, label="OPENCLAW_CONFIG"))
    if not _has_available_home():
        raise ValueError(
            "Cannot resolve default openclaw config path: home directory is unavailable or blank"
        )
    return str(Path.home() / ".openclaw" / "openclaw.json")


# ── Gateway ────────────────────────────────────────────────────────────────────


def ensure_user_session_persistent() -> None:
    """Enable loginctl linger so /run/user/{uid} survives detached sessions."""
    try:
        user = (os.environ.get("USER")
                or subprocess.check_output(
                    ["id", "-un"], text=True, encoding="utf-8", errors="replace"
                ).strip())
    except Exception:
        return

    try:
        result = subprocess.run(
            ["loginctl", "show-user", user, "--property=Linger"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5)
        if result.returncode == 0 and "Linger=yes" in result.stdout:
            return
    except Exception as e:
        log(f"[WARNING] Could not query linger status: {e}. "
            "Run 'loginctl enable-linger' manually to avoid "
            "session cleanup during long batch runs.")
        return

    try:
        subprocess.run(
            ["loginctl", "enable-linger", user],
            check=True, capture_output=True, timeout=10)
        log(f"[setup] Enabled loginctl linger for user '{user}'")
    except Exception as e:
        log(f"[WARNING] Could not enable linger: {e}. "
            "Run 'loginctl enable-linger' manually to avoid "
            "session cleanup during long batch runs.")


def _gateway_env(config_path: str | Path | None = None) -> dict[str, str]:
    """Build env dict ensuring user-bus access and pinned OpenClaw paths."""
    resolved = _resolve_config_path(config_path)
    abs_config = os.path.abspath(os.path.expanduser(resolved))
    env = os.environ.copy()
    env.pop("OPENCLAW_HOME", None)
    env.pop("OPENCLAW_PROFILE", None)
    env["OPENCLAW_CONFIG"] = abs_config
    env["OPENCLAW_CONFIG_PATH"] = abs_config
    env["OPENCLAW_STATE_DIR"] = os.path.dirname(abs_config)
    uid = os.getuid()
    runtime_dir = f"/run/user/{uid}"
    env.setdefault("XDG_RUNTIME_DIR", runtime_dir)
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime_dir}/bus")
    return env


class UserBusError(RuntimeError):
    """The user-bus socket required by openclaw gateway commands is unreachable."""


def _check_user_bus(env: dict) -> None:
    """Pre-flight check: verify user-bus socket is reachable.

    Raises UserBusError with actionable diagnostics if not.
    """
    runtime_dir = env.get("XDG_RUNTIME_DIR", "")
    bus_path = os.path.join(runtime_dir, "bus")
    issues: list[str] = []
    if not os.path.isdir(runtime_dir):
        issues.append(f"XDG_RUNTIME_DIR={runtime_dir} does not exist")
    elif not os.path.exists(bus_path):
        issues.append(f"D-Bus socket not found: {bus_path}")
    if issues:
        msg = (
            "User-bus pre-check failed — openclaw gateway commands will not work.\n"
            f"  {'; '.join(issues)}\n"
            f"  Env: XDG_RUNTIME_DIR={runtime_dir}, "
            f"DBUS_SESSION_BUS_ADDRESS={env.get('DBUS_SESSION_BUS_ADDRESS', '<unset>')}\n"
            "  Fix: ensure 'systemctl --user' works in this shell, "
            "or start batch from a login session (ssh / machinectl shell)."
        )
        raise UserBusError(msg)


def _validate_gateway_port(port: object, field: str) -> None:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError(f"{field} must be an integer between 1 and 65535")


def _config_object(value: object, field: str) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    raise ValueError(f"OpenClaw {field} must be a JSON object")


def _gateway_settings(config: object) -> dict[str, Any]:
    """A restart can supply its own port, but explicit settings must be valid."""
    root = _config_object(config, "config root")
    gateway = _config_object(root.get("gateway", {}), "gateway")
    if "port" in gateway:
        _validate_gateway_port(gateway["port"], "gateway.port")
    return gateway


def check_gateway(config_path: str) -> int:
    try:
        resolved = _expand_openclaw_path(config_path, label="config_path")
        _validate_config_target(resolved, config_path)
        with open(resolved, encoding="utf-8-sig") as f:
            gateway = _gateway_settings(json.load(f))
        if "port" not in gateway:
            raise ValueError("missing gateway.port")
        port = gateway["port"]
    except (OSError, ValueError, RecursionError) as exc:
        log(f"[WARN] Cannot check gateway config {config_path}: {exc}")
        return 0
    try:
        r = httpx.get(f"http://127.0.0.1:{port}/health", timeout=3, trust_env=False)
        if r.status_code == 200:
            return port
    except Exception as e:
        log(f"[DEBUG] gateway health probe failed: {e}")
    return 0


def _decode_subprocess_output(output: bytes | str | None) -> str:
    if isinstance(output, bytes):
        return output.decode(errors="replace").strip()
    if isinstance(output, str):
        return output.strip()
    return ""


def stop_gateway(config_path: str | Path | None = None):
    """Stop gateway before cleanup to eliminate file-watcher races."""
    env = _gateway_env(config_path)
    try:
        result = subprocess.run(
            ["openclaw", "gateway", "stop"],
            capture_output=True, timeout=30, env=env)
    except subprocess.TimeoutExpired as exc:
        log(f"[WARN] gateway stop timed out after {exc.timeout}s: {exc}")
        return
    except (subprocess.SubprocessError, OSError) as exc:
        log(f"[WARN] gateway stop failed: {exc}")
        return
    if result.returncode != 0:
        stderr = result.stderr.decode(errors="replace").strip()
        log(f"[WARN] gateway stop exited with code {result.returncode}: {stderr}")
    time.sleep(2)


def restart_gateway(config_path: str, gateway_port: int):
    """Restart openclaw gateway to pick up new config."""
    _validate_gateway_port(gateway_port, "gateway_port")
    resolved_config = _expand_openclaw_path(config_path, label="config_path")
    _validate_config_target(resolved_config, config_path)
    config_path_str = str(resolved_config)
    if not os.path.dirname(config_path_str):
        config_path_str = os.path.abspath(config_path_str)
    try:
        with open(config_path_str, encoding="utf-8-sig") as f:
            config = json.load(f)
    except RecursionError:
        raise RuntimeError(
            f"OpenClaw config is nested too deeply to restart: {config_path_str}"
        ) from None
    gateway = _gateway_settings(config)
    env = _gateway_env(config_path_str)
    _check_user_bus(env)
    if "mode" not in gateway:
        # Only a rewrite needs exact numbers; a plain restart does not.
        config = load_config_for_update(config_path_str)
        gateway = _gateway_settings(config)
        gateway["mode"] = "local"
        config["gateway"] = gateway
        try:
            atomic_write_config(config_path_str, config)
        except ValueError as exc:
            raise RuntimeError(
                f"cannot rewrite OpenClaw config to restart: {exc}"
            ) from None

    # Use 'restart' instead of 'stop' + 'start' — stop removes agent config
    try:
        result = subprocess.run(
            ["openclaw", "gateway", "restart"],
            capture_output=True, timeout=30, env=env)
    except subprocess.TimeoutExpired as exc:
        log(f"[ERROR] gateway restart timed out after {exc.timeout}s: {exc}")
        stderr = _decode_subprocess_output(exc.stderr)
        stdout = _decode_subprocess_output(exc.stdout)
        if stderr:
            log(f"[ERROR] gateway restart stderr: {stderr}")
        if stdout:
            log(f"[ERROR] gateway restart stdout: {stdout}")
        return False
    except (subprocess.SubprocessError, OSError) as exc:
        log(f"[ERROR] gateway restart failed: {exc}")
        return False
    if result.returncode != 0:
        stderr = _decode_subprocess_output(result.stderr)
        stdout = _decode_subprocess_output(result.stdout)
        log(f"[ERROR] gateway restart exited with code {result.returncode}: {stderr}")
        if stdout:
            log(f"[ERROR] gateway restart stdout: {stdout}")
        return False

    time.sleep(2)

    health_url = f"http://127.0.0.1:{gateway_port}/health"
    last_err = None
    for _ in range(45):
        try:
            r = httpx.get(health_url, timeout=3, trust_env=False)
            if r.status_code == 200:
                time.sleep(8)
                return True
            last_err = f"HTTP {r.status_code}"
        except Exception as e:
            last_err = str(e)
        time.sleep(1)

    log(f"[ERROR] gateway health check failed after 45s (last error: {last_err})")
    return False


# ── Tool / agent configuration ─────────────────────────────────────────────────

def configure_tools(
    task_yaml: str,
    port_offset: int = 0,
    sandbox_url: str = None,
    config_path: str | None = None,
) -> tuple[str, ToolInjector, Any]:
    """Register per-task MCP server and configure agent.

    When sandbox_url is provided, sandbox tools are also registered.

    Returns (agent_id, injector, context) so the caller can clean up later.
    """
    injector = ToolInjector(_resolve_config_path(config_path))
    ctx = injector.configure(task_yaml, port_offset=port_offset, sandbox_url=sandbox_url)
    return ctx.agent_id, injector, ctx


# ── Mock service lifecycle ─────────────────────────────────────────────────────

_MCP_BRIDGE_MODULES = (
    "ce_runner.mcp_mock_services",
    "ce_runner.mcp_sandbox_tools",
)
_NON_MOCK_SERVICE_EXECUTABLES = frozenset({
    "grep", "egrep", "fgrep", "rg", "ag", "pgrep", "pkill", "pytest",
    "vim", "nvim", "vi", "nano", "less", "more", "cat", "tail", "head",
    "git", "sed", "awk",
})
_NON_MOCK_SERVICE_PY_MODULES = frozenset({
    "pytest", "unittest", "ruff", "flake8", "mypy",
})
_OPENCLAW_BIN_NAMES = frozenset({
    "openclaw", "openclaw.mjs", "openclaw.js", "openclaw.cjs",
    "openclaw.cmd", "openclaw.exe", "openclaw.bat",
})
_NODE_BIN_NAMES = frozenset({"node", "node.exe", "nodejs", "nodejs.exe"})
_ENV_VALUE_FLAGS = frozenset({
    "-u", "--unset", "-C", "--chdir", "-S", "--split-string",
})
_NODE_VALUE_FLAGS = frozenset({
    "-r", "--require", "--import", "--loader", "--experimental-loader",
    "--input-type", "-C", "--conditions", "--env-file", "--env-file-if-exists",
    "--redirect-warnings", "--title", "--diagnostic-dir",
})
_OPENCLAW_VALUE_FLAGS = frozenset({
    "-c", "--config", "--profile", "--log-level", "--cwd", "--state-dir",
})
_ASGI_WSGI_RUNNERS = frozenset({"uvicorn", "gunicorn"})
_SERVICE_EXEC_MODULES = frozenset({"ce_runner._service_exec"})
_UVICORN_VALUE_FLAGS = frozenset({
    "--app-dir", "--backlog", "--env-file", "--fd", "--forwarded-allow-ips",
    "--h11-max-incomplete-event-size", "--header", "--host", "--http",
    "--interface", "--lifespan", "--limit-concurrency", "--limit-max-requests",
    "--limit-max-requests-jitter", "--log-config", "--log-level", "--loop",
    "--port", "--reload-delay", "--reload-dir", "--reload-exclude",
    "--reload-include", "--root-path", "--ssl-ca-certs", "--ssl-cert-reqs",
    "--ssl-certfile", "--ssl-ciphers", "--ssl-keyfile",
    "--ssl-keyfile-password", "--ssl-version", "--timeout-graceful-shutdown",
    "--timeout-keep-alive", "--timeout-worker-healthcheck", "--uds",
    "--workers", "--ws", "--ws-max-queue", "--ws-max-size",
    "--ws-per-message-deflate", "--ws-ping-interval", "--ws-ping-timeout",
})
_GUNICORN_VALUE_FLAGS = frozenset({
    "--access-logfile", "--access-logformat", "--backlog", "--bind",
    "--ca-certs", "--cert-reqs", "--certfile", "--chdir", "--ciphers",
    "--config", "--control-socket", "--control-socket-mode",
    "--dogstatsd-tags", "--env", "--error-logfile", "--forwarded-allow-ips",
    "--graceful-timeout", "--group", "--header-map", "--http-parser",
    "--keep-alive", "--keyfile", "--limit-request-field_size",
    "--limit-request-fields", "--limit-request-line", "--log-config",
    "--log-config-json", "--log-file", "--log-level", "--log-syslog-facility",
    "--log-syslog-prefix", "--log-syslog-to", "--logger-class",
    "--max-requests", "--max-requests-jitter", "--name", "--paste",
    "--paste-global", "--pid", "--proxy-allow-from", "--pythonpath",
    "--raw-env", "--reload-engine", "--reload-extra-file", "--ssl-version",
    "--statsd-host", "--statsd-prefix", "--threads", "--timeout",
    "--tmp-upload-dir", "--umask", "--user", "--worker-class",
    "--worker-connections", "--worker-tmp-dir", "--workers",
})
_GUNICORN_SHORT_VALUE_FLAGS = frozenset({
    "b", "c", "e", "g", "k", "m", "n", "p", "t", "u", "w",
})
_SHELL_LONG_VALUE_FLAGS = frozenset({"--rcfile", "--init-file"})
_SHELL_SHORT_VALUE_FLAGS = frozenset({"o", "O"})


@dataclass(frozen=True)
class _ProcessEntry:
    pid: int
    ppid: int
    pgid: int | None
    args: str


def _safe_getpgrp() -> int | None:
    """Return the caller's process group ID, or None if unavailable."""
    getpgrp = getattr(os, "getpgrp", None)
    if getpgrp is None:
        return None
    try:
        return getpgrp()
    except OSError:
        return None


def _safe_getpgid(pid: int) -> int | None:
    """Return *pid*'s process group ID, or None if os.getpgid is unavailable."""
    getpgid = getattr(os, "getpgid", None)
    if getpgid is None:
        return None
    return getpgid(pid)


def _tokenize_args(args: str) -> list[str]:
    """Split a ``ps`` command string into tokens without breaking Windows paths."""
    if '"' in args or "'" in args:
        posix = os.name != "nt"
        try:
            tokens = shlex.split(args, posix=posix)
        except ValueError:
            return args.split()
        if not posix:
            cleaned: list[str] = []
            for tok in tokens:
                if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                    cleaned.append(tok[1:-1])
                else:
                    cleaned.append(tok)
            return cleaned
        return tokens
    return args.split()


def _normalize_task_yaml(path: str) -> str:
    """Normalize a task YAML path for exact cross-platform comparison."""
    return os.path.normpath(os.path.abspath(path))


def _exe_basename(token: str) -> str:
    """Return the lowercased basename of *token* across POSIX and Windows paths."""
    return token.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _unwrap_env_tokens(tokens: list[str]) -> list[str]:
    """Strip leading ``env [opts] [VAR=VAL ...]`` wrappers from command tokens."""
    idx = 0
    while idx < len(tokens) and _exe_basename(tokens[idx]) in ("env", "env.exe"):
        idx += 1
        opts_done = False
        while idx < len(tokens):
            tok = tokens[idx]
            if not opts_done and tok == "--":
                opts_done = True
                idx += 1
            elif not opts_done and tok in _ENV_VALUE_FLAGS:
                idx += 2
            elif not opts_done and tok.startswith("-"):
                idx += 1
            elif "=" in tok and not tok.startswith("="):
                idx += 1
            else:
                break
    return tokens[idx:]


def _is_non_target_tool(tokens: list[str]) -> bool:
    """Return True when *tokens* invoke an editor, search tool, or test runner."""
    unwrapped = _unwrap_env_tokens(tokens)
    if not unwrapped:
        return True
    exe = _exe_basename(unwrapped[0]).removesuffix(".exe")
    if exe in _NON_MOCK_SERVICE_EXECUTABLES:
        return True
    for idx, tok in enumerate(unwrapped[:-1]):
        if tok == "-m":
            mod_root = unwrapped[idx + 1].split(".")[0].lower()
            if mod_root in _NON_MOCK_SERVICE_PY_MODULES:
                return True
    return False


def _find_openclaw_agent_invocation(tokens: list[str]) -> tuple[int, int] | None:
    """Return ``(openclaw_idx, subcmd_idx)`` for an ``openclaw agent`` command."""
    if not tokens:
        return None
    exe = _exe_basename(tokens[0])
    openclaw_idx: int | None = None
    if exe in _OPENCLAW_BIN_NAMES:
        openclaw_idx = 0
    elif exe in _NODE_BIN_NAMES:
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--":
                if i + 1 < len(tokens) and _exe_basename(tokens[i + 1]) in _OPENCLAW_BIN_NAMES:
                    openclaw_idx = i + 1
                break
            if tok in ("-e", "--eval", "-p", "--print") or tok.startswith(("--eval=", "--print=")):
                start = i + 2 if tok in ("-e", "--eval", "-p", "--print") else i + 1
                try:
                    dash_idx = tokens.index("--", start)
                except ValueError:
                    return None
                if dash_idx + 1 < len(tokens) and _exe_basename(tokens[dash_idx + 1]) in _OPENCLAW_BIN_NAMES:
                    openclaw_idx = dash_idx + 1
                break
            if tok in _NODE_VALUE_FLAGS:
                i += 2
            elif tok.startswith("-"):
                i += 1
            else:
                if _exe_basename(tok) in _OPENCLAW_BIN_NAMES:
                    openclaw_idx = i
                break
    else:
        return None

    if openclaw_idx is None:
        return None
    j = openclaw_idx + 1
    while j < len(tokens):
        tok = tokens[j]
        if tok == "--":
            return None
        if tok in _OPENCLAW_VALUE_FLAGS:
            j += 2
        elif tok.startswith("-"):
            j += 1
        else:
            return (openclaw_idx, j) if tok == "agent" else None
    return None


def _is_openclaw_agent_args(args: str, markers: list[str]) -> bool:
    """Return True when *args* invokes ``openclaw agent`` with a non-blank marker."""
    effective_markers = [m for m in markers if isinstance(m, str) and m.strip()]
    if not effective_markers:
        return False
    tokens = _unwrap_env_tokens(_tokenize_args(args))
    match = _find_openclaw_agent_invocation(tokens)
    if match is None:
        return False
    openclaw_idx, subcmd_idx = match
    arg_text = " ".join(
        tok for idx, tok in enumerate(tokens[openclaw_idx + 1:], start=openclaw_idx + 1)
        if idx != subcmd_idx
    )
    return any(m in arg_text for m in effective_markers)


def _is_mcp_bridge_args(args: str) -> bool:
    """Return True when *args* invokes a ce_runner MCP stdio bridge."""
    tokens = _tokenize_args(args)
    if _is_non_target_tool(tokens):
        return False
    return any(tok in _MCP_BRIDGE_MODULES for tok in tokens)


def _args_match_task_yaml(args: str, target_path: str) -> bool:
    """Return True when *args* passes *target_path* to ``--task-yaml``."""
    target_norm = _normalize_task_yaml(target_path)
    tokens = _tokenize_args(args)
    for idx, tok in enumerate(tokens):
        if tok.startswith("--task-yaml="):
            raw_val = tok.split("=", 1)[1]
            if raw_val and _normalize_task_yaml(raw_val) == target_norm:
                return True
        elif tok == "--task-yaml" and idx + 1 < len(tokens):
            parts: list[str] = []
            for candidate in tokens[idx + 1:]:
                if parts and candidate.startswith("-"):
                    break
                parts.append(candidate)
                if _normalize_task_yaml(" ".join(parts)) == target_norm:
                    return True
    return False


def _is_mock_target(token: str) -> bool:
    """Return True when an invocation target names a mock_services script/module."""
    path_parts = [p for p in token.replace("\\", "/").split("/") if p]
    if "mock_services" in path_parts:
        return True
    last_part = path_parts[-1] if path_parts else token
    return "mock_services" in [p for p in last_part.replace(":", ".").split(".") if p]


def _extract_asgi_wsgi_target(exe: str, args: list[str]) -> str | None:
    """Return the first positional ASGI/WSGI app target for uvicorn/gunicorn."""
    runner = exe.lower()
    value_flags = _UVICORN_VALUE_FLAGS if runner == "uvicorn" else _GUNICORN_VALUE_FLAGS
    short_value_flags = _GUNICORN_SHORT_VALUE_FLAGS if runner == "gunicorn" else frozenset()
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            idx += 1
            break
        if tok.startswith("--"):
            if "=" in tok or tok not in value_flags:
                idx += 1
            else:
                idx += 2
            continue
        if tok.startswith("-") and len(tok) > 1:
            takes_separate_value = False
            for pos, ch in enumerate(tok[1:], start=1):
                if ch in short_value_flags:
                    takes_separate_value = pos == len(tok) - 1
                    break
            idx += 2 if takes_separate_value else 1
            continue
        return tok
    return args[idx] if idx < len(args) else None


def _extract_shell_script(args: list[str]) -> str | None:
    """Return the script target for POSIX shell invocations, or None for -c/-s."""
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok in {"--", "-"}:
            idx += 1
            break
        if tok.startswith("--"):
            if "=" in tok or tok not in _SHELL_LONG_VALUE_FLAGS:
                idx += 1
            else:
                idx += 2
            continue
        if tok[:1] in {"-", "+"} and len(tok) > 1:
            is_minus = tok[0] == "-"
            takes_separate_value = False
            for pos, ch in enumerate(tok[1:], start=1):
                if is_minus and ch in {"c", "s"}:
                    return None
                if ch in _SHELL_SHORT_VALUE_FLAGS:
                    takes_separate_value = pos == len(tok) - 1
                    break
            idx += 2 if takes_separate_value else 1
            continue
        return tok
    return args[idx] if idx < len(args) else None


def _is_mock_service_tokens(tokens: list[str], depth: int = 0) -> bool:
    """Return True when *tokens* execute an HTTP mock service as the invocation target."""
    unwrapped = _unwrap_env_tokens(tokens)
    if not unwrapped:
        return False
    if any("mcp_mock_services" in tok for tok in tokens):
        return False
    exe_token = unwrapped[0]
    exe = _exe_basename(exe_token).removesuffix(".exe")
    if exe in _NON_MOCK_SERVICE_EXECUTABLES:
        return False
    if exe in {"sh", "bash", "dash", "zsh", "ksh"}:
        script = _extract_shell_script(unwrapped[1:])
        return script is not None and _is_mock_target(script)
    if exe.startswith(("python", "pypy")):
        idx = 1
        while idx < len(unwrapped):
            tok = unwrapped[idx]
            if tok == "--":
                idx += 1
                break
            if tok == "--check-hash-based-pycs":
                idx += 2
                continue
            if tok.startswith("--"):
                idx += 1
                continue
            if tok.startswith("-") and tok != "-":
                module: str | None = None
                mod_args_idx = idx + 1
                takes_separate_value = False
                for pos, ch in enumerate(tok[1:], start=1):
                    if ch == "c":
                        return False
                    if ch == "m":
                        if pos < len(tok) - 1:
                            module = tok[pos + 1:]
                            mod_args_idx = idx + 1
                        elif idx + 1 < len(unwrapped):
                            module = unwrapped[idx + 1]
                            mod_args_idx = idx + 2
                        else:
                            return False
                        break
                    if ch in {"W", "X"}:
                        takes_separate_value = pos == len(tok) - 1
                        break
                if module is not None:
                    mod_root = module.split(".")[0].lower()
                    if mod_root in _NON_MOCK_SERVICE_PY_MODULES:
                        return False
                    if module.lower() in _SERVICE_EXEC_MODULES:
                        if depth >= 3:
                            return False
                        return _is_mock_service_tokens(
                            unwrapped[mod_args_idx:], depth + 1
                        )
                    if mod_root in _ASGI_WSGI_RUNNERS:
                        if depth >= 3:
                            return False
                        target = _extract_asgi_wsgi_target(
                            mod_root, unwrapped[mod_args_idx:]
                        )
                        return target is not None and _is_mock_target(target)
                    return _is_mock_target(module)
                idx += 2 if takes_separate_value else 1
                continue
            break
        if idx >= len(unwrapped):
            return False
        script = unwrapped[idx]
        if _exe_basename(script) == "_service_exec.py":
            if depth >= 3:
                return False
            return _is_mock_service_tokens(unwrapped[idx + 1:], depth + 1)
        return _is_mock_target(script)
    if exe in _ASGI_WSGI_RUNNERS:
        target = _extract_asgi_wsgi_target(exe, unwrapped[1:])
        return target is not None and _is_mock_target(target)
    return _is_mock_target(exe_token)


def _is_mock_service_args(args: str) -> bool:
    """Return True when *args* belongs to a spawned HTTP mock service."""
    return _is_mock_service_tokens(_tokenize_args(args))


def _parse_ps_output(stdout: str) -> list[_ProcessEntry]:
    """Parse ``ps -ww -eo pid,ppid[,pgid],args`` output into entries."""
    # Split only on LF so Unicode line separators inside argv cannot forge rows.
    lines = stdout.strip().split("\n")
    if not lines[0].strip():
        return []

    header_cols = lines[0].upper().split()
    has_pgid = "PGID" in header_cols

    entries: list[_ProcessEntry] = []
    for line in lines[1:]:
        if has_pgid:
            parts = line.strip().split(None, 3)
            if len(parts) < 4:
                continue
            if not all(re.fullmatch(r"[0-9]{1,10}", field) for field in parts[:3]):
                continue
            pid = int(parts[0])
            ppid = int(parts[1])
            pgid: int | None = int(parts[2])
            args = parts[3]
        else:
            parts = line.strip().split(None, 2)
            if len(parts) < 3:
                continue
            if not all(re.fullmatch(r"[0-9]{1,10}", field) for field in parts[:2]):
                continue
            pid = int(parts[0])
            ppid = int(parts[1])
            pgid = None
            args = parts[2]
        if pid <= 0:
            continue
        entries.append(_ProcessEntry(pid=pid, ppid=ppid, pgid=pgid, args=args))
    return entries


def _snapshot_processes(log_prefix: str) -> list[_ProcessEntry] | None:
    """Capture a process table snapshot including PID, PPID, PGID, and argv."""
    try:
        result = subprocess.run(
            ["ps", "-ww", "-eo", "pid,ppid,pgid,args"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except Exception as e:
        log(f"[{log_prefix}] ps failed: {e}")
        return None
    if isinstance(result.returncode, int) and result.returncode != 0:
        log(f"[{log_prefix}] ps exited with code {result.returncode}")
        return None
    return _parse_ps_output(result.stdout or "")


def _protected_pids(entries: list[_ProcessEntry], my_pid: int) -> set[int]:
    """Return PIDs that must never be signaled (init, self, and self's ancestors)."""
    ppid_by_pid = {entry.pid: entry.ppid for entry in entries}
    protected: set[int] = {1, my_pid}
    current = ppid_by_pid.get(my_pid)
    while current is not None and current > 1 and current not in protected:
        protected.add(current)
        current = ppid_by_pid.get(current)
    return protected


def _expand_target_tree(
    entries: list[_ProcessEntry],
    root_pids: list[int],
    protected: set[int],
) -> list[int]:
    """Expand matched root PIDs to include all non-protected descendants."""
    children_by_ppid: dict[int, list[int]] = {}
    for entry in entries:
        if entry.pid != entry.ppid:
            children_by_ppid.setdefault(entry.ppid, []).append(entry.pid)

    ordered: list[int] = []
    seen: set[int] = set()
    for root in root_pids:
        if root in protected or root in seen:
            continue
        queue = [root]
        while queue:
            pid = queue.pop(0)
            if pid in protected or pid in seen:
                continue
            seen.add(pid)
            ordered.append(pid)
            queue.extend(children_by_ppid.get(pid, ()))
    return ordered


def _signal_process_or_group(
    pid: int,
    pgid: int | None,
    caller_pgid: int | None,
    *,
    sig: int = signal.SIGTERM,
    allow_pgid: bool = True,
) -> bool:
    """Terminate an isolated process group when safe, otherwise signal *pid*.

    Returns True if ``os.killpg`` succeeded, False if ``os.kill`` was used.
    """
    killpg = getattr(os, "killpg", None)
    if (
        allow_pgid
        and killpg is not None
        and pgid is not None
        and pgid > 1
        and (caller_pgid is None or pgid != caller_pgid)
    ):
        try:
            killpg(pgid, sig)
            return True
        except (ProcessLookupError, PermissionError):
            raise
        except OSError:
            pass
    os.kill(pid, sig)
    return False


def _terminate_targets(
    entries: list[_ProcessEntry],
    root_pids: list[int],
    *,
    sig: int = signal.SIGTERM,
) -> list[int]:
    """Terminate matched targets and descendants without harming shared-PGID peers.

    ``os.killpg(pgid, sig)`` is only used when *pgid* is distinct from init and
    the caller's process group AND every live process in the snapshot belonging
    to *pgid* is inside the target tree.  Otherwise each target PID and its
    captured descendants are signaled individually via ``os.kill``.
    """
    my_pid = os.getpid()
    caller_pgid = _safe_getpgrp()
    protected = _protected_pids(entries, my_pid)
    ordered_targets = _expand_target_tree(entries, root_pids, protected)
    if not ordered_targets:
        return []

    target_set = set(ordered_targets)
    pgid_by_pid: dict[int, int | None] = {}
    pgid_members: dict[int, set[int]] = {}
    non_target_pids: set[int] = set()
    skip_targets: set[int] = set()
    unknown_non_target_pgid = False

    for entry in entries:
        pgid = entry.pgid
        if pgid is None:
            try:
                pgid = _safe_getpgid(entry.pid)
            except ProcessLookupError:
                if entry.pid in target_set:
                    skip_targets.add(entry.pid)
                continue
            except PermissionError:
                if entry.pid in target_set:
                    skip_targets.add(entry.pid)
                else:
                    non_target_pids.add(entry.pid)
                    unknown_non_target_pgid = True
                continue
            except OSError:
                pgid = None
                if entry.pid not in target_set:
                    unknown_non_target_pgid = True

        pgid_by_pid[entry.pid] = pgid
        if entry.pid not in target_set:
            non_target_pids.add(entry.pid)
        if pgid is not None:
            pgid_members.setdefault(pgid, set()).add(entry.pid)

    safe_pgids: set[int] = set()
    if not unknown_non_target_pgid and getattr(os, "killpg", None) is not None:
        for pgid, members in pgid_members.items():
            if (
                pgid > 1
                and (caller_pgid is None or pgid != caller_pgid)
                and pgid not in non_target_pids
                and pgid not in protected
                and members.issubset(target_set)
                and members.isdisjoint(protected)
            ):
                safe_pgids.add(pgid)

    reaped: list[int] = []
    signaled_pgids: set[int] = set()
    failed_pgids: set[int] = set()
    for pid in ordered_targets:
        if pid in skip_targets:
            continue
        pgid = pgid_by_pid.get(pid)
        if pgid is not None and pgid in signaled_pgids:
            reaped.append(pid)
            continue
        if pgid is not None and pgid in failed_pgids:
            continue

        allow_pgid = pgid is not None and pgid in safe_pgids
        try:
            used_pgid = _signal_process_or_group(
                pid, pgid, caller_pgid, sig=sig, allow_pgid=allow_pgid,
            )
            if used_pgid and pgid is not None:
                signaled_pgids.add(pgid)
            reaped.append(pid)
        except (ProcessLookupError, PermissionError):
            if allow_pgid and pgid is not None:
                failed_pgids.add(pgid)
    return reaped


def cleanup_mock_services() -> int:
    """Terminate spawned mock service processes and their worker descendants.

    Uses ``ps -ww -eo pid,ppid,pgid,args`` with a bounded timeout and filters
    out test runners, editors, grep, and ``ce_runner.mcp_mock_services`` MCP
    stdio bridges so unrelated processes are spared.
    """
    entries = _snapshot_processes("mock-service-cleanup")
    if entries is None:
        return 0

    root_pids = [
        entry.pid for entry in entries
        if _is_mock_service_args(entry.args)
    ]
    reaped = _terminate_targets(entries, root_pids, sig=signal.SIGTERM)
    if reaped:
        log(f"[mock-service-cleanup] reaped {len(reaped)} pids")
    return len(reaped)


def reap_orphan_agent_processes(markers: list[str] | None = None,
                                orphans_only: bool = False):
    """Reap stray openclaw agent processes tagged with a claw-eval marker.

    Scans ``ps -ww -eo pid,ppid,pgid,args`` and terminates processes whose
    parsed argv invokes ``openclaw agent`` (directly, via ``env``, or through
    ``node`` / ``--eval ... --``) with at least one non-blank marker from
    *markers* (default ``["claweval-"]``), sparing ``openclaw gateway``,
    blank markers, and unrelated host tools, editors, or test runners.  Also
    covers openclaw MCP stdio bridge processes
    (``python -m ce_runner.mcp_mock_services`` /
    ``ce_runner.mcp_sandbox_tools``) which have no ``openclaw``/``claweval-``
    tokens in their argv.  Termination uses process-group SIGTERM only when the
    group contains no non-target peers (e.g. ``openclaw gateway``), otherwise
    signaling matched PIDs and their descendant trees individually.
    Best-effort: per-process failures are swallowed so one stuck pid never
    blocks the rest.

    When *orphans_only* is True only processes that have been reparented to
    init (PPID == 1) are reaped (along with their descendants) — used by the
    conservative background sweep to avoid killing processes belonging to the
    in-flight chunk.
    """
    if markers is None:
        markers = ["claweval-"]
    effective_markers = [m for m in markers if isinstance(m, str) and m.strip()]

    entries = _snapshot_processes("reap-orphan")
    if entries is None:
        return

    root_pids: list[int] = []
    for entry in entries:
        is_openclaw_match = (
            bool(effective_markers)
            and _is_openclaw_agent_args(entry.args, effective_markers)
        )
        is_bridge_match = _is_mcp_bridge_args(entry.args)
        if not (is_openclaw_match or is_bridge_match):
            continue
        if orphans_only and entry.ppid != 1:
            continue
        root_pids.append(entry.pid)

    reaped = _terminate_targets(entries, root_pids, sig=signal.SIGTERM)
    if reaped:
        log(f"[reap-orphan] reaped pids: {reaped} "
            f"(orphans_only={orphans_only})")


def kill_mcp_bridges(task_yaml: str | None = None) -> int:
    """Reap leaked openclaw MCP stdio bridge processes.

    The gateway forks ``python -m ce_runner.mcp_mock_services`` and
    ``python -m ce_runner.mcp_sandbox_tools`` per agent session but never
    disposes them after a run (the ``openclaw agent`` CLI does not forward
    ``cleanupBundleMcpOnRunEnd`` to the gateway).  These bridges accumulate
    across a chunk and consume a lot of memory.

    When *task_yaml* is provided, only bridges whose ``--task-yaml`` argument
    matches that exact normalized path are killed — safe to call from a
    per-task completion callback while other tasks are still in flight.  When
    None, all matching bridges are killed (used at chunk boundary / emergency
    cleanup).

    Uses process-group SIGTERM only when the PGID is isolated to the matched
    bridge(s) and their descendants; when a bridge shares its PGID with
    ``openclaw gateway`` or sibling tasks, signals only the bridge PID and its
    descendants.  Returns the number of pids terminated.
    """
    entries = _snapshot_processes("mcp-bridge-cleanup")
    if entries is None:
        return 0

    root_pids: list[int] = []
    for entry in entries:
        if not _is_mcp_bridge_args(entry.args):
            continue
        if task_yaml is not None and not _args_match_task_yaml(entry.args, task_yaml):
            continue
        root_pids.append(entry.pid)

    reaped = _terminate_targets(entries, root_pids, sig=signal.SIGTERM)
    if reaped:
        log(f"[mcp-bridge-cleanup] reaped {len(reaped)} pids "
            f"(task_yaml={task_yaml})")
    return len(reaped)


def reset_services(task_yaml: str | None = None, *, after_start: bool = False):
    """Reset remaining services via reset endpoints.

    If *task_yaml* is given, reset endpoints are read from the task YAML
    (preferred). After startup, a probed service must clear its audit.
    Without task YAML, fall back to the hardcoded ``RESET_PATHS``.
    """
    if task_yaml:
        reset_services_with_offset(task_yaml, port_offset=0, after_start=after_start)
        return
    for port, path in RESET_PATHS.items():
        try:
            httpx.post(
                f"http://localhost:{port}{path}", json={}, timeout=3, trust_env=False
            )
        except Exception:
            pass


def start_mock_services(task_yaml: str, task_dir: str):
    """Start mock services required by the task (port_offset=0)."""
    start_mock_services_with_offset(task_yaml, task_dir, port_offset=0)


# ── Cleanup ────────────────────────────────────────────────────────────────────

def cleanup_session(session_file: str, session_id: str = ""):
    """Remove openclaw session file and associated artifacts.

    Cleans up:
    1. The session JSONL file in SESSIONS_DIR (UUID-named)
    2. Associated checkpoint/reset/deleted files in the same directory
    3. Temporary /tmp/openclaw_agent_* result JSON and error log files

    Called after trace conversion succeeds, since the session data has been
    converted to a claw-eval trace and is no longer needed.
    """
    # 1. Remove session JSONL and associated files (checkpoint, deleted, reset)
    if session_file and os.path.exists(session_file):
        session_path = Path(session_file)
        session_dir = session_path.parent
        stem = session_path.stem  # UUID, e.g. "04df1b8b-..."
        try:
            session_path.unlink(missing_ok=True)
            for f in session_dir.glob(f"{glob.escape(stem)}.*"):
                f.unlink(missing_ok=True)
        except Exception:
            pass

    # A run's PID can prefix another PID. Only remove the exact initial
    # and continuation filenames written by agent.py.
    if session_id and Path(session_id).name == session_id:
        temp_dir = Path("/tmp")
        for suffix in ("", "_cont"):
            for filename in (
                f"openclaw_agent_result_{session_id}{suffix}.json",
                f"openclaw_agent_{session_id}{suffix}.err",
            ):
                try:
                    (temp_dir / filename).unlink(missing_ok=True)
                except OSError as exc:
                    log(f"[cleanup] failed to remove {filename}: {exc}")


def cleanup_config(context=None, config_path: str = None, skip_dirs: bool = False,
                   *, preserve_session_file: str | None = None):
    """Remove task agents and clean up generated files.

    If *context* is provided (ToolInjectionContext from configure_tools),
    uses it for targeted cleanup. Otherwise falls back to cleaning all
    claweval- agents (backward compat for batch mode).

    Config mutations are done via direct JSON manipulation + atomic write,
    bypassing openclaw's ``writeConfigFile`` which has a size-drop gate that
    rejects writes shrinking the file by >50% — a common scenario when
    removing agents with large tool allow/deny lists.

    When *skip_dirs* is False (the default), also removes leftover agent
    directories from disk (*~/.openclaw/agents/claweval-*/).
    Set *skip_dirs* to True via config option ``runner.skip_cleanup_agent_dirs``
    to keep session artefacts for debugging.
    """
    cleanup_path = _resolve_config_path(config_path, context=context)
    if context is not None:
        # Targeted cleanup for a single task
        injector = ToolInjector(cleanup_path)
        injector.cleanup(
            context,
            skip_dirs=skip_dirs,
            preserve_session_file=preserve_session_file,
        )
        return

    # Fallback: clean all claweval- agents (single-task and batch cleanup)
    try:
        config = load_config_for_update(cleanup_path)
        if not isinstance(config, dict):
            raise ValueError(
                f"Expected JSON object in OpenClaw config {cleanup_path}, "
                f"got {type(config).__name__}"
            )

        agents_section = _ensure_dict(config, "agents")
        raw_agents_list = agents_section.get("list")
        agents_list = raw_agents_list if isinstance(raw_agents_list, list) else []
        removed_ids = [
            a["id"] for a in agents_list if _is_claweval_agent_entry(a)
        ]

        # Batch-remove agents from config
        agents_section["list"] = [
            a for a in agents_list if not _is_claweval_agent_entry(a)
        ]

        # Remove all ce-runner MCP server entries (ce-mock-*, ce-sb-*, claw-eval-*)
        mcp_section = config.get("mcp")
        servers = mcp_section.get("servers") if isinstance(mcp_section, dict) else None
        if isinstance(servers, dict):
            stale_keys = [
                k for k in servers
                if isinstance(k, str)
                and k.startswith(("claw-eval-", "ce-mock-", "ce-sb-"))
            ]
            for k in stale_keys:
                del servers[k]

        # Restore tools profile without discarding other user tools settings
        tools_section = _ensure_dict(config, "tools")
        tools_section["profile"] = "coding"
        atomic_write_config(cleanup_path, config)

        for aid in removed_ids:
            task_id = aid[len("claweval-"):]
            try:
                cleanup_task_skill(task_id, config_path=cleanup_path)
            except TypeError:
                try:
                    cleanup_task_skill(task_id)
                except OSError:
                    pass
            except OSError:
                pass

        if not skip_dirs:
            # A failed archive may leave the only raw transcript under an agent.
            state_dir = Path(cleanup_path).parent
            if not _is_path_link(state_dir):
                try:
                    retained = _resolve_retained_path(preserve_session_file)
                except (OSError, RuntimeError, TypeError, ValueError) as exc:
                    log(
                        "[cleanup] skipping directory cleanup: "
                        f"failed to resolve preserve_session_file "
                        f"{preserve_session_file!r}: {exc}"
                    )
                else:
                    agents_root = state_dir / "agents"
                    for aid in removed_ids:
                        if not _is_safe_claweval_agent_id(aid):
                            log(f"[cleanup] skipping unsafe agent directory id: {aid!r}")
                            continue
                        agent_slug = aid.lower()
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
                                if _is_path_link(allowed_parent, strict_errors=True):
                                    continue
                                if _is_path_link(target, strict_errors=True):
                                    log(
                                        f"[cleanup] skipping unowned directory link: {target}"
                                    )
                                    continue
                                _remove_owned_dir_or_link(
                                    target,
                                    allowed_parent,
                                    unlink_links=False,
                                )
                            except OSError as exc:
                                log(f"[cleanup] rmtree {target} failed: {exc}")
    except FileNotFoundError:
        return
    except ValueError as exc:
        # Cleanup stays best effort, but a refused config must not go unnoticed.
        log(f"[cleanup] config cleanup failed: {exc}")
    except Exception as exc:
        log(f"[cleanup] config cleanup failed: {exc}")
