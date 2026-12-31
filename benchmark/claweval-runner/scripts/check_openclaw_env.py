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

"""Check if openclaw environment is clean (not polluted by ce-runner).

Usage:
    python scripts/check_openclaw_env.py                  # Check only
    python scripts/check_openclaw_env.py --fix            # Check and fix
    python scripts/check_openclaw_env.py --config PATH    # Custom openclaw.json

Exit codes:
    0 - Environment is clean (or cleanup succeeded)
    1 - Environment has ce-runner artifacts (check only)
    2 - Cleanup failed
"""

from __future__ import annotations

import errno
import io
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from config_paths import (  # noqa: E402
    expand_config_path as _expand_path,
    has_available_home as _has_available_home,
    has_control_chars as _has_control_chars,
    validate_file_target as _validate_file_target,
)

_DEFAULT_OPENCLAW_CONFIG = _expand_path("~/.openclaw/openclaw.json") if _has_available_home() else None


def _initial_openclaw_config() -> Path | None:
    try:
        return _normalize_path_arg(os.environ.get("OPENCLAW_CONFIG"), label="OPENCLAW_CONFIG") or _DEFAULT_OPENCLAW_CONFIG
    except ValueError:
        return None


def _normalize_path_arg(path: str | Path | None, *, label: str = "--config") -> Path | None:
    """Return a validated, expanded Path for *path*, or None when blank/unset."""
    if path is None:
        return None
    raw = os.fsdecode(os.fspath(path))
    if raw.strip() or _has_control_chars(raw):
        return _expand_path(raw, label=label)
    return None


_INITIAL_OPENCLAW_CONFIG = _initial_openclaw_config()
OPENCLAW_CONFIG = _INITIAL_OPENCLAW_CONFIG


def _configure_output_streams() -> None:
    """Prevent UnicodeEncodeError on ASCII/non-UTF-8 locales (e.g. LC_ALL=C)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="replace")
            except (OSError, ValueError):
                pass


def resolve_openclaw_config_path(config_path: str | Path | None = None) -> Path:
    """Resolve openclaw.json path: explicit arg > patched global > env > default."""
    normalized = _normalize_path_arg(config_path, label="--config")
    if normalized is not None:
        return normalized
    if OPENCLAW_CONFIG != _INITIAL_OPENCLAW_CONFIG:
        patched = _normalize_path_arg(OPENCLAW_CONFIG, label="OPENCLAW_CONFIG")
        if patched is not None:
            return patched
    env_config = _normalize_path_arg(os.environ.get("OPENCLAW_CONFIG"), label="OPENCLAW_CONFIG")
    if env_config is not None:
        return env_config
    return _expand_path("~/.openclaw/openclaw.json", label="default config path")


def _is_claweval_agent(agent: object) -> bool:
    """Return True when *agent* has a claweval-* id (case-insensitive)."""
    if not isinstance(agent, dict):
        return False
    agent_id = agent.get("id")
    return isinstance(agent_id, str) and agent_id.lower().startswith("claweval-")


_CLAWEVAL_MCP_PREFIXES = ("claw-eval-", "ce-mock-", "ce-sb-")


def _is_claweval_mcp_server(key: object) -> bool:
    """Return True when *key* names a ce-runner MCP server (case-insensitive)."""
    return isinstance(key, str) and key.lower().startswith(_CLAWEVAL_MCP_PREFIXES)


def _write_fd_utf8(fd: int, data: str) -> None:
    """Write UTF-8 text + trailing newline to *fd*, fsync, and always close *fd*."""
    try:
        f_obj = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    with f_obj as f:
        f.write(data)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())


def atomic_write_config(config_path: str | Path, config: dict) -> None:
    """Atomically write *config* as UTF-8 JSON to *config_path* and sync backups.

    Uses write-to-tempfile + fsync + ``os.replace()`` so the gateway's chokidar
    watcher never observes a half-written file, preserves symlinks by resolving
    the target path before replacement, and refreshes ``.last-good`` and
    ``.bak`` atomically at ``0o600`` before widening permissions on the target
    file so the gateway's size-drop guard cannot restore stale ``claweval-*``
    entries after cleanup.
    """
    if not isinstance(config, dict):
        raise ValueError("OpenClaw config must be a JSON object")
    link_path = _normalize_path_arg(config_path, label="config_path")
    if link_path is None:
        raise ValueError("config_path must not be empty")
    _validate_file_target(link_path, raw=config_path, label="Config path")
    try:
        target = link_path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise OSError(f"Cannot resolve config path {link_path}: {exc}") from exc
    if target.is_dir():
        raise IsADirectoryError(f"Config path is a directory: {target}")

    try:
        data = json.dumps(config, indent=2, ensure_ascii=False, allow_nan=False)
    except RecursionError:
        raise ValueError(
            f"cannot write OpenClaw config {config_path}: it is nested too deeply to serialize"
        ) from None
    target_str = str(target)
    config_dir = str(target.parent)

    existing_mode: int | None = None
    try:
        existing_mode = stat.S_IMODE(target.stat().st_mode)
    except OSError:
        pass

    fd, tmp_path = tempfile.mkstemp(
        prefix=".openclaw-cfg-", suffix=".tmp", dir=config_dir
    )
    try:
        _write_fd_utf8(fd, data)

        # Sync .last-good and .bak at 0o600 before applying existing_mode to
        # tmp_path so backups never experience a permission-widening window.
        backup_targets: list[tuple[str, str]] = []
        for suffix in (".last-good", ".bak"):
            backup_targets.append((target_str + suffix, config_dir))
            if link_path.is_symlink():
                link_backup = Path(str(link_path) + suffix)
                if (
                    str(link_backup) != target_str + suffix
                    and link_backup.exists()
                    and not link_backup.is_symlink()
                ):
                    backup_targets.append((str(link_backup), str(link_path.parent)))

        for backup_path, backup_dir in backup_targets:
            bak_tmp: str | None = None
            try:
                bak_fd, bak_tmp = tempfile.mkstemp(
                    prefix=".openclaw-cfg-", suffix=".bak.tmp", dir=backup_dir
                )
                _write_fd_utf8(bak_fd, data)
                os.chmod(bak_tmp, 0o600)
                os.replace(bak_tmp, backup_path)
                bak_tmp = None
            except OSError:
                if bak_tmp is not None:
                    try:
                        os.unlink(bak_tmp)
                    except OSError:
                        pass

        if existing_mode is not None:
            try:
                os.chmod(tmp_path, existing_mode)
            except OSError:
                pass

        os.replace(tmp_path, target_str)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# Non-target host tools, Python runners, and env flags filtered from ps scans
# (mirroring ce_runner.infra so check_openclaw_env.py stays standalone).
_NON_MOCK_SERVICE_EXECUTABLES = frozenset({
    "grep", "egrep", "fgrep", "rg", "ag", "pgrep", "pkill", "pytest",
    "vim", "nvim", "vi", "nano", "less", "more", "cat", "tail", "head",
    "git", "sed", "awk",
})
_NON_MOCK_SERVICE_PY_MODULES = frozenset({
    "pytest", "unittest", "ruff", "flake8", "mypy",
})
_ENV_VALUE_FLAGS = frozenset({
    "-u", "--unset", "-C", "--chdir", "-S", "--split-string",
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


def _load_json_noting_rewrite_problems(stream: Any, rewrite_problems: list[str]) -> Any:
    """Parse JSON, noting each number or repeated key that a rewrite would lose.

    A read-only check only needs the parsed values, so these never fail the
    load. The rules are the ones in ``configure_openclaw.py``; both scripts run
    standalone. The notes do not repeat the number or the key.
    """

    def object_pairs_hook(pairs: list[tuple[str, Any]]) -> dict:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            rewrite_problems.append(
                "it contains an object with a repeated key, "
                "and rewriting it would keep only the last value"
            )
        return fields

    def parse_float(token: str) -> float:
        value = float(token)
        try:
            # Compare values, not text: 1.10 and 1e2 may be reformatted safely.
            exact = math.isfinite(value) and Decimal(token) == Decimal(json.dumps(value))
        except InvalidOperation:
            exact = False
        if not exact:
            rewrite_problems.append(
                "it contains a number that cannot be rewritten without changing its value"
            )
        return value

    def parse_int(token: str) -> int | float:
        try:
            return int(token)
        except ValueError:  # beyond Python's limit on integer digits
            rewrite_problems.append("it contains an integer that is too long to rewrite")
            return float(token)

    def parse_constant(token: str) -> float:
        rewrite_problems.append(
            "it contains NaN or Infinity, which standard JSON does not allow"
        )
        return float(token)

    return json.load(
        stream,
        object_pairs_hook=object_pairs_hook,
        parse_float=parse_float,
        parse_int=parse_int,
        parse_constant=parse_constant,
    )


def _read_config_document(config_path: Path) -> str:
    """Return the config text decoded as UTF-8, dropping a leading UTF-8 BOM.

    Windows PowerShell 5 ``Set-Content -Encoding UTF8`` and several editors
    prepend a BOM; plain ``encoding="utf-8"`` would leak it into ``json.load``
    and make a valid config look like invalid JSON.
    """
    with open(config_path, "rb") as stream:
        return stream.read().decode("utf-8-sig")


def _describe_config_error(
    exc: OSError | UnicodeDecodeError | json.JSONDecodeError,
    config_path: Path,
) -> str:
    """Build the same human-readable failure line for each load error kind."""
    kind = (
        "not valid UTF-8" if isinstance(exc, UnicodeDecodeError)
        else "invalid JSON" if isinstance(exc, json.JSONDecodeError)
        else "unreadable"
    )
    return f"config is {kind} ({config_path}): {exc}"


def _load_config(
    resolved_config: Path, rewrite_problems: list[str] | None = None
) -> tuple[dict | None, str | None]:
    """Load openclaw.json as a dict; returns ``(None, None)`` if absent or ``(None, err)`` if invalid.

    Content that a rewrite would change is noted in *rewrite_problems*.
    """
    try:
        is_symlink, exists = resolved_config.is_symlink(), resolved_config.exists()
    except OSError as exc:
        return None, f"cannot inspect config {resolved_config}: {exc}"
    if is_symlink and not exists:
        return None, f"config symlink is broken: {resolved_config}"
    if not exists:
        return None, None
    if resolved_config.is_dir():
        return None, f"config path is a directory: {resolved_config}"
    try:
        text = _read_config_document(resolved_config)
        config = _load_json_noting_rewrite_problems(
            io.StringIO(text), [] if rewrite_problems is None else rewrite_problems
        )
    except RecursionError:
        return None, f"config is nested too deeply to inspect ({resolved_config})"
    except (UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
        return None, _describe_config_error(exc, resolved_config)
    if not isinstance(config, dict):
        return None, f"config root must be a JSON object ({resolved_config}), got {type(config).__name__}"
    return config, None


def _expect_section(parent: dict, key: str, expected: type, label: str, issues: list[str]):
    """Return ``parent.get(key)`` when it matches *expected*, else record an issue and return empty."""
    value = parent.get(key)
    if value is None:
        return expected()
    if not isinstance(value, expected):
        kind = "object" if expected is dict else "list"
        issues.append(f"invalid config section '{label}': expected {kind}, got {type(value).__name__}")
        return expected()
    return value


def check_config(config_path: str | Path | None = None) -> list[str]:
    """Check openclaw.json for ce-runner artifacts."""
    issues: list[str] = []
    resolved_config = resolve_openclaw_config_path(config_path)

    config, load_error = _load_config(resolved_config)
    if load_error is not None:
        return [load_error]
    if config is None:
        # A machine that never ran openclaw has no config to pollute, and
        # fix_env() already tolerates this state ("skipping config cleanup").
        # Reporting it as an issue made check-only exit 1 and --fix exit 2 on
        # clean environments, breaking the documented exit-code contract.
        return []

    # Check agents
    agents_section = _expect_section(config, "agents", dict, "agents", issues)
    agents = _expect_section(agents_section, "list", list, "agents.list", issues)
    claweval_agents = [a["id"] for a in agents if _is_claweval_agent(a)]
    if claweval_agents:
        issues.append(f"claweval agents in config: {claweval_agents}")

    # Check mcp.servers
    mcp_section = _expect_section(config, "mcp", dict, "mcp", issues)
    servers = _expect_section(mcp_section, "servers", dict, "mcp.servers", issues)
    for key in servers:
        if _is_claweval_mcp_server(key):
            issues.append(f"mcp.server '{key}' still present")

    # Check tools config
    tools = _expect_section(config, "tools", dict, "tools", issues)
    if tools.get("profile") == "minimal":
        issues.append(f"tools.profile is 'minimal' (should be 'coding')")
    if "alsoAllow" in tools:
        issues.append(f"tools.alsoAllow still set: {tools['alsoAllow']}")

    return issues


def _tokenize_args(args: str) -> list[str]:
    """Split a ``ps`` command string into tokens without breaking Windows paths."""
    if '"' not in args and "'" not in args:
        return args.split()
    posix = os.name != "nt"
    try:
        tokens = shlex.split(args, posix=posix)
    except ValueError:
        return args.split()
    if posix:
        return tokens
    return [
        t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ('"', "'") else t
        for t in tokens
    ]


def _exe_basename(token: str) -> str:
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


def _is_mock_target(token: str) -> bool:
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


def _parse_ps_entries(stdout: str) -> list[tuple[int, int | None, str]]:
    """Parse ``ps -ww -eo pid,ppid,args`` (or legacy 2-col ``pid,args``) output."""
    # Other Unicode line separators can be part of a process argument.
    lines = stdout.strip().split("\n")
    if not lines[0].strip():
        return []
    has_ppid = "PPID" in lines.pop(0).upper().split()
    entries: list[tuple[int, int | None, str]] = []
    for line in lines:
        parts = line.strip().split(None, 2 if has_ppid else 1)
        if len(parts) < (3 if has_ppid else 2):
            continue
        if not all(re.fullmatch(r"[0-9]{1,10}", field) for field in parts[:-1]):
            continue
        pid = int(parts[0])
        ppid = int(parts[1]) if has_ppid else None
        if pid > 0:
            entries.append((pid, ppid, parts[2] if has_ppid else parts[1]))
    return entries


def _protected_pids(entries: list[tuple[int, int | None, str]], my_pid: int) -> set[int]:
    """Return PIDs that must never be matched or signaled (init, self, and ancestors)."""
    ppid_by_pid = {pid: ppid for pid, ppid, _ in entries if ppid is not None}
    protected: set[int] = {1, my_pid}
    current = ppid_by_pid.get(my_pid)
    while current is not None and current > 1 and current not in protected:
        protected.add(current)
        current = ppid_by_pid.get(current)
    return protected


def _read_ps_entries() -> tuple[list[tuple[int, int | None, str]], str | None]:
    """Return ``(entries, error)`` from one wide ``ps -ww`` snapshot."""
    try:
        result = subprocess.run(
            ["ps", "-ww", "-eo", "pid,ppid,args"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except FileNotFoundError:
        return [], None
    except subprocess.TimeoutExpired:
        return [], "ps timed out while checking mock_services processes"
    except OSError as exc:
        return [], f"failed to inspect mock_services processes: {exc}"

    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        suffix = f": {detail}" if detail else ""
        return [], f"ps exited with status {result.returncode}{suffix}"
    return _parse_ps_entries(result.stdout or ""), None


def _match_mock_processes(
    entries: list[tuple[int, int | None, str]], protected: set[int]
) -> list[tuple[int, str]]:
    """Return ``[(pid, cmdline)]`` for matching mock_services workers."""
    return [
        (pid, cmd)
        for pid, _, cmd in entries
        if pid not in protected and _is_mock_service_args(cmd)
    ]


def _scan_mock_processes() -> tuple[list[tuple[int, str]], str | None]:
    """Return ``([(pid, cmdline)], error)`` for leftover mock_services workers."""
    entries, error = _read_ps_entries()
    if error is not None:
        return [], error
    return _match_mock_processes(entries, _protected_pids(entries, os.getpid())), None


def _expand_target_tree(
    entries: list[tuple[int, int | None, str]],
    roots: list[int],
    protected: set[int],
) -> list[int]:
    """Expand matched roots to their non-protected descendants."""
    children: dict[int, list[int]] = {}
    for pid, ppid, _ in entries:
        if ppid is not None and pid != ppid:
            children.setdefault(ppid, []).append(pid)
    ordered: list[int] = []
    seen: set[int] = set()
    queue = [pid for pid in roots if pid not in protected]
    while queue:
        pid = queue.pop(0)
        if pid in protected or pid in seen:
            continue
        seen.add(pid)
        ordered.append(pid)
        queue.extend(children.get(pid, ()))
    return ordered


def _target_group_map(
    entries: list[tuple[int, int | None, str]],
    targets: list[int],
    protected: set[int],
) -> dict[int, int]:
    """Map target PIDs to an owned process group when every member is targeted."""
    if os.name != "posix":
        return {}
    killpg = getattr(os, "killpg", None)
    getpgid = getattr(os, "getpgid", None)
    getpgrp = getattr(os, "getpgrp", None)
    if not (callable(killpg) and callable(getpgid) and callable(getpgrp)):
        return {}
    try:
        caller = getpgrp()
    except OSError:
        return {}
    if type(caller) is not int or caller <= 0:
        return {}
    target_set = set(targets)
    pgids: dict[int, int] = {}
    unknown_non_target_pgid = False
    for pid, _, _ in entries:
        try:
            pgid = getpgid(pid) if pid > 1 else None
        except ProcessLookupError:
            continue
        except OSError:
            if pid not in target_set:
                unknown_non_target_pgid = True
            continue
        if type(pgid) is int and pgid > 1:
            pgids[pid] = pgid
    if unknown_non_target_pgid:
        return {}
    members: dict[int, set[int]] = {}
    for pid, pgid in pgids.items():
        members.setdefault(pgid, set()).add(pid)
    groups: dict[int, int] = {}
    for pid in targets:
        pgid = pgids.get(pid)
        if pgid is None or pgid == caller or pgid in protected:
            continue
        group = members[pgid]
        if group <= target_set and group.isdisjoint(protected):
            groups[pid] = pgid
    return groups


def _signal_target(pid: int, pgid: int | None, sig: int, killpg: object) -> None:
    """Signal the owned process group when available, otherwise just *pid*."""
    if pgid is not None and callable(killpg):
        try:
            killpg(pgid, sig)
            return
        except ProcessLookupError:
            pass
        except OSError:
            pass
    os.kill(pid, sig)


def _find_mock_processes() -> list[tuple[int, str]]:
    """Return [(pid, cmdline)] of leftover mock_services worker processes."""
    found, _ = _scan_mock_processes()
    return found


def check_processes() -> list[str]:
    """Check for leftover mock_services processes occupying ports 9100-9116."""
    found, error = _scan_mock_processes()
    if error is not None:
        return [error]
    return [f"mock_services process pid={pid}: {cmd}" for pid, cmd in found]


def check_docker_containers() -> list[str]:
    """Check for leftover claw-eval Docker containers occupying sandbox ports."""
    try:
        result = subprocess.run(
            ["docker", "container", "ls", "-a",
             "--filter", "label=app=claw-eval",
             "--format", "{{.ID}} {{.Names}} {{.Status}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except FileNotFoundError:
        return []
    except subprocess.TimeoutExpired:
        return ["docker container ls timed out"]
    except OSError as exc:
        return [f"docker container ls failed: {exc}"]

    if result.returncode != 0:
        detail = ((result.stderr or "") + "\n" + (result.stdout or "")).strip()
        detail = detail.splitlines()[-1][:300] if detail else f"exit code {result.returncode}"
        return [f"docker container ls failed (status {result.returncode}): {detail}"]

    containers = []
    for line in (result.stdout or "").strip().splitlines():
        if line.strip():
            containers.append(line.strip())
    return [f"stale container: {c}" for c in containers]


def _config_entries(config: Path) -> set[Path]:
    """Collect every directory entry needed to reach the config and its backups."""
    pending = [
        Path(str(base) + suffix)
        for base in (config.absolute(), config.resolve())
        for suffix in ("", ".bak", ".last-good")
    ]
    visited: set[Path] = set()
    protected: set[Path] = set()
    while pending:
        path = pending.pop()
        if not path.name or path in visited:
            continue
        visited.add(path)

        # Two paths can reach the same file through different directory links.
        # Follow each original parent even when the final entry is already known.
        pending.append(path.parent)
        entry = path.parent.resolve() / path.name
        if entry in protected:
            continue
        protected.add(entry)
        try:
            mode = entry.lstat().st_mode
        except FileNotFoundError:
            # An optional backup can be absent while its parent links are live.
            continue
        if stat.S_ISLNK(mode):
            pending.append(entry.parent / entry.readlink())
    return protected


def _iterdir_safe(directory: Path, protected: set[Path]) -> tuple[list[Path], str | None]:
    """List cleanup candidates without reporting protected entries as stale."""
    try:
        # Compare the link itself so unrelated aliases remain removable.
        parent = directory.resolve()
        candidates = [
            path for path in directory.iterdir() if parent / path.name not in protected
        ]
        return sorted(candidates), None
    except (OSError, RuntimeError) as exc:
        return [], f"cannot inspect directory {directory}: {exc}"


def check_filesystem(config_path: str | Path | None = None) -> list[str]:
    """Check filesystem for ce-runner artifacts."""
    issues: list[str] = []
    config_file = resolve_openclaw_config_path(config_path)
    openclaw_dir = config_file.parent

    if not openclaw_dir.is_dir():
        return []

    try:
        protected = _config_entries(config_file)
    except (OSError, RuntimeError) as exc:
        return [f"cannot inspect config paths for {config_file}: {exc}"]

    # Check workspace-claweval-* directories
    entries, err = _iterdir_safe(openclaw_dir, protected)
    if err is not None:
        issues.append(err)
    for d in entries:
        if d.name.lower().startswith("workspace-claweval-"):
            issues.append(f"workspace dir exists: {d}")

    # Check agents/claweval-* directories
    agents_dir = openclaw_dir / "agents"
    if agents_dir.is_dir():
        agent_entries, err = _iterdir_safe(agents_dir, protected)
        if err is not None:
            issues.append(err)
        for d in agent_entries:
            if d.name.lower().startswith("claweval-"):
                issues.append(f"agent dir exists: {d}")

    # Check mcporter/claw-eval-*.json files
    mcporter_dir = openclaw_dir / "mcporter"
    if mcporter_dir.is_dir():
        mcporter_entries, err = _iterdir_safe(mcporter_dir, protected)
        if err is not None:
            issues.append(err)
        for f in mcporter_entries:
            name_lower = f.name.lower()
            if name_lower.startswith("claw-eval-") and name_lower.endswith(".json"):
                issues.append(f"mcporter config exists: {f}")

    return issues


def _fix_agents(config: dict) -> list[str]:
    """Remove claweval- agents directly from config dict.

    Mutates *config* in place (does not call openclaw CLI) to avoid the
    size-drop gate that rejects writes shrinking the file by >50%.
    """
    removed: list[str] = []
    agents_section = config.get("agents")
    if not isinstance(agents_section, dict):
        return removed
    agents = agents_section.get("list")
    if not isinstance(agents, list):
        return removed
    claweval_agents = [a for a in agents if _is_claweval_agent(a)]

    if claweval_agents:
        agents_section["list"] = [
            a for a in agents if not _is_claweval_agent(a)
        ]
        removed = [a["id"] for a in claweval_agents]

    return removed


def _fix_mcp_servers(config: dict) -> list[str]:
    """Remove ce-runner MCP servers from config."""
    removed: list[str] = []
    mcp_section = config.get("mcp")
    if not isinstance(mcp_section, dict):
        return removed
    servers = mcp_section.get("servers")
    if not isinstance(servers, dict):
        return removed
    for key in list(servers):
        if _is_claweval_mcp_server(key):
            del servers[key]
            removed.append(key)
    return removed


def _fix_tools(config: dict) -> list[str]:
    """Fix tools config: restore profile to 'coding', remove alsoAllow."""
    fixed: list[str] = []
    tools = config.get("tools")
    if not isinstance(tools, dict):
        return fixed
    if tools.get("profile") == "minimal":
        tools["profile"] = "coding"
        fixed.append("tools.profile → 'coding'")
    if "alsoAllow" in tools:
        del tools["alsoAllow"]
        fixed.append("removed tools.alsoAllow")
    return fixed


def _fix_processes() -> list[str]:
    """Kill leftover mock_services workers and their descendants (SIGTERM, then SIGKILL)."""
    killed: list[str] = []
    entries, error = _read_ps_entries()
    if error is not None:
        print(f"  ⚠️  {error}")
        return killed
    protected = _protected_pids(entries, os.getpid())
    procs = _match_mock_processes(entries, protected)
    if not procs:
        return killed

    cmd_by_pid = {pid: cmd for pid, _, cmd in entries}
    targets = _expand_target_tree(entries, [pid for pid, _ in procs], protected)
    recorded_pids: set[int] = set()
    killpg = getattr(os, "killpg", None) if os.name == "posix" else None
    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)

    def record_kill(pid: int) -> None:
        killed.append(f"killed pid={pid}: {cmd_by_pid.get(pid, '')[:60]}")
        recorded_pids.add(pid)

    def signal_targets(pid_list: list[int], sig: int, verb: str, group_map: dict[int, int]) -> None:
        signaled_groups: set[int] = set()
        for pid in pid_list:
            pgid = group_map.get(pid)
            if pgid is not None and pgid in signaled_groups:
                if sig == sigkill:
                    record_kill(pid)
                continue
            try:
                _signal_target(pid, pgid, sig, killpg)
            except ProcessLookupError:
                killed.append(f"already exited pid={pid}")
                recorded_pids.add(pid)
            except Exception as e:
                print(f"  ⚠️  Failed to {verb} {pid}: {e}")
            else:
                if pgid is not None:
                    signaled_groups.add(pgid)
                if sig == sigkill:
                    record_kill(pid)

    signal_targets(targets, signal.SIGTERM, "SIGTERM", _target_group_map(entries, targets, protected))
    time.sleep(0.5)

    entries2, error2 = _read_ps_entries()
    surviving_pids: set[int] = set()
    if error2 is None:
        protected2 = _protected_pids(entries2, os.getpid())
        current = {pid for pid, _, _ in entries2}
        matched2 = _match_mock_processes(entries2, protected2)
        survivors = _expand_target_tree(entries2, [pid for pid, _ in matched2], protected2)
        survivors.extend(pid for pid in targets if pid in current and pid not in survivors)
        survivors = [pid for pid in survivors if pid not in recorded_pids]
        signal_targets(survivors, sigkill, "SIGKILL", _target_group_map(entries2, survivors, protected2))
        surviving_pids = {pid for pid in current if pid not in recorded_pids}
    else:
        print(f"  ⚠️  {error2}")
    for pid in targets:
        if pid not in surviving_pids and pid not in recorded_pids:
            killed.append(f"terminated pid={pid}: {cmd_by_pid.get(pid, '')[:60]}")
            recorded_pids.add(pid)
    return killed


def _fix_docker_containers() -> list[str]:
    """Remove leftover claw-eval Docker containers."""
    removed: list[str] = []
    try:
        result = subprocess.run(
            ["docker", "container", "ls", "-a", "-q",
             "--filter", "label=app=claw-eval"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return removed

    if result.returncode != 0:
        detail = ((result.stderr or "") + "\n" + (result.stdout or "")).strip()
        detail = detail.splitlines()[-1][:300] if detail else f"exit code {result.returncode}"
        print(f"  ⚠️  docker container ls failed (status {result.returncode}): {detail}")
        return removed
    if not (result.stdout or "").strip():
        return removed

    seen: set[str] = set()
    container_ids: list[str] = []
    for raw_cid in result.stdout.strip().split():
        if not raw_cid or raw_cid.startswith("-") or raw_cid in seen:
            continue
        seen.add(raw_cid)
        container_ids.append(raw_cid)

    for cid in container_ids:
        try:
            rm_result = subprocess.run(
                ["docker", "rm", "-f", "--", cid],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if rm_result.returncode == 0:
                removed.append(f"removed container {cid}")
            else:
                print(
                    f"  ⚠️  Failed to remove container {cid}: {(rm_result.stderr or '').strip()}"
                )
        except Exception as e:
            print(f"  ⚠️  Failed to remove container {cid}: {e}")

    return removed


_REMOVAL_FUNCS = (os.unlink, os.remove, os.rmdir)


def _handle_readonly_remove(func, path: str, exc: BaseException) -> None:
    """Make read-only non-symlink paths writable before retrying removal."""
    if not isinstance(exc, PermissionError) or func not in _REMOVAL_FUNCS:
        raise exc
    target = Path(path)
    if target.is_symlink():
        raise exc
    try:
        parent = target.parent
        if parent.exists() and not parent.is_symlink():
            os.chmod(parent, stat.S_IMODE(parent.stat().st_mode) | stat.S_IWUSR | stat.S_IXUSR)
        mode = stat.S_IMODE(target.stat().st_mode)
        extra = stat.S_IWUSR | (stat.S_IXUSR if target.is_dir() else 0)
        os.chmod(target, mode | extra)
    except OSError:
        raise exc
    func(path)


def _remove_file_artifact(path: Path) -> None:
    """Unlink a regular file or symlink without deleting a real directory."""
    if not path.is_symlink() and path.is_dir():
        raise IsADirectoryError(f"Refusing to recursively remove directory: {path}")
    try:
        path.unlink()
    except PermissionError:
        if path.is_symlink():
            raise
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
            os.chmod(path, mode | stat.S_IWUSR)
        except OSError:
            pass
        path.unlink()


def _remove_artifact_path(path: Path) -> None:
    """Remove a ce-runner artifact whether it is a directory, file, or symlink."""
    if path.is_symlink() or not path.is_dir():
        path.unlink()
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_handle_readonly_remove)
    else:
        shutil.rmtree(
            path,
            onerror=lambda func, p, exc_info: _handle_readonly_remove(func, p, exc_info[1]),
        )


def _fix_filesystem(config_path: str | Path | None = None) -> list[str]:
    """Remove leftover ce-runner directories and files."""
    removed: list[str] = []
    config_file = resolve_openclaw_config_path(config_path)
    openclaw_dir = config_file.parent

    if not openclaw_dir.is_dir():
        return []

    # Establish the full set before the first removal, including backup links.
    try:
        protected = _config_entries(config_file)
    except (OSError, RuntimeError) as exc:
        print(f"  ⚠️  cannot inspect config paths for {config_file}: {exc}")
        return []

    # Remove workspace-claweval-* directories
    entries, err = _iterdir_safe(openclaw_dir, protected)
    if err is not None:
        print(f"  ⚠️  {err}")
    for d in entries:
        if d.name.lower().startswith("workspace-claweval-"):
            try:
                _remove_artifact_path(d)
                removed.append(f"removed {d}")
            except OSError as e:
                print(f"  ⚠️  Failed to remove {d}: {e}")

    # Remove agents/claweval-* directories
    agents_dir = openclaw_dir / "agents"
    if agents_dir.is_dir():
        agent_entries, err = _iterdir_safe(agents_dir, protected)
        if err is not None:
            print(f"  ⚠️  {err}")
        for d in agent_entries:
            if d.name.lower().startswith("claweval-"):
                try:
                    _remove_artifact_path(d)
                    removed.append(f"removed {d}")
                except OSError as e:
                    print(f"  ⚠️  Failed to remove {d}: {e}")

    # Remove mcporter/claw-eval-*.json files
    mcporter_dir = openclaw_dir / "mcporter"
    if mcporter_dir.is_dir():
        mcporter_entries, err = _iterdir_safe(mcporter_dir, protected)
        if err is not None:
            print(f"  ⚠️  {err}")
        for f in mcporter_entries:
            name_lower = f.name.lower()
            if name_lower.startswith("claw-eval-") and name_lower.endswith(".json"):
                try:
                    _remove_file_artifact(f)
                    removed.append(f"removed {f}")
                except OSError as e:
                    print(f"  ⚠️  Failed to remove {f}: {e}")

    return removed


def fix_env(config_path: str | Path | None = None) -> bool:
    """Perform cleanup of all ce-runner artifacts. Returns True on success."""
    _configure_output_streams()
    actions: list[str] = []
    resolved_config = resolve_openclaw_config_path(config_path)

    rewrite_problems: list[str] = []
    config, config_error = _load_config(resolved_config, rewrite_problems)
    if config_error is not None:
        print(f"  ⚠️  {config_error}, skipping config cleanup")
    elif config is None:
        print(f"  Config not found: {resolved_config}, skipping config cleanup")
    else:
        # These change only the loaded copy until the config is written.
        config_actions = [f"deleted agent: {aid}" for aid in _fix_agents(config)]
        config_actions += [f"removed mcp.server: {key}" for key in _fix_mcp_servers(config)]
        config_actions += [f"fixed {fix}" for fix in _fix_tools(config)]

        # Write back if config changed
        if config_actions:
            try:
                if rewrite_problems:
                    raise ValueError(rewrite_problems[0])
                atomic_write_config(resolved_config, config)
                actions += config_actions
                actions.append(f"wrote updated config: {resolved_config}")
            except (OSError, ValueError) as exc:
                print(f"  ⚠️  Failed to write config {resolved_config}: {exc}")

    # Kill leftover mock_services processes (must precede fs cleanup,
    # otherwise stale processes keep recreating sockets)
    proc_killed = _fix_processes()
    actions.extend(proc_killed)

    # Remove leftover Docker containers (must precede fs cleanup,
    # containers may hold ports needed by the next run)
    docker_removed = _fix_docker_containers()
    actions.extend(docker_removed)

    # Remove leftover filesystem artifacts
    fs_removed = _fix_filesystem(config_path) if config_path else _fix_filesystem()
    actions.extend(fs_removed)

    if actions:
        print(f"  Cleanup actions ({len(actions)}):")
        for action in actions:
            print(f"    ✓ {action}")

    # Final check to verify environment is clean
    remaining_config = check_config(config_path) if config_path else check_config()
    remaining_fs = (
        check_filesystem(config_path) if config_path else check_filesystem()
    )
    remaining_issues = (remaining_config + remaining_fs
                        + check_processes() + check_docker_containers())
    if remaining_issues:
        print(f"\n  ⚠️  {len(remaining_issues)} issue(s) remain after cleanup:")
        for issue in remaining_issues:
            print(f"    ✗ {issue}")
        return False

    if not actions:
        print("  Nothing to clean up")

    return True


def _nonblank_config_arg(value: str) -> str:
    import argparse

    if not value.strip():
        raise argparse.ArgumentTypeError("--config must not be empty")
    if "\x00" in value:
        raise argparse.ArgumentTypeError("--config must not contain NUL bytes")
    if _has_control_chars(value):
        raise argparse.ArgumentTypeError("--config must not contain control characters")
    return value


def _raw_config_source(effective_config: str | None) -> tuple[str | Path | None, str]:
    if effective_config is not None:
        return effective_config, "--config"
    if OPENCLAW_CONFIG != _INITIAL_OPENCLAW_CONFIG and OPENCLAW_CONFIG is not None:
        raw = os.fsdecode(os.fspath(OPENCLAW_CONFIG))
        if raw.strip() or _has_control_chars(raw):
            return OPENCLAW_CONFIG, "OPENCLAW_CONFIG"
    env_cfg = os.environ.get("OPENCLAW_CONFIG")
    if env_cfg is not None and (env_cfg.strip() or _has_control_chars(env_cfg)):
        return env_cfg, "OPENCLAW_CONFIG"
    return None, "default config path"


def main(argv: list[str] | None = None):
    import argparse

    _configure_output_streams()

    parser = argparse.ArgumentParser(
        description="Check (and optionally fix) openclaw environment for ce-runner artifacts",
    )
    parser.add_argument("--fix", action="store_true",
                        help="Perform cleanup of ce-runner artifacts")
    parser.add_argument(
        "--config", "-c", default=None, type=_nonblank_config_arg,
        help="Path to openclaw.json (default: $OPENCLAW_CONFIG or ~/.openclaw/openclaw.json)",
    )
    args = parser.parse_args(argv)
    effective_config = args.config
    try:
        resolved_config = resolve_openclaw_config_path(effective_config)
        raw_source, source_label = _raw_config_source(effective_config)
        _validate_file_target(resolved_config, raw=raw_source, label=source_label)
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.fix:
        print("Checking and fixing openclaw environment...")
    else:
        print("Checking openclaw environment...")
    print(f"Config: {resolved_config}")
    print()

    config_issues = (
        check_config(effective_config) if effective_config is not None else check_config()
    )
    fs_issues = (
        check_filesystem(effective_config)
        if effective_config is not None
        else check_filesystem()
    )
    proc_issues = check_processes()
    docker_issues = check_docker_containers()
    all_issues = config_issues + fs_issues + proc_issues + docker_issues

    if config_issues:
        print("Config issues:")
        for issue in config_issues:
            print(f"  ✗ {issue}")
        print()

    if fs_issues:
        print("Filesystem issues:")
        for issue in fs_issues:
            print(f"  ✗ {issue}")
        print()

    if proc_issues:
        print("Process issues:")
        for issue in proc_issues:
            print(f"  ✗ {issue}")
        print()

    if docker_issues:
        print("Docker container issues:")
        for issue in docker_issues:
            print(f"  ✗ {issue}")
        print()

    if not all_issues:
        print("✅ Environment is clean")
        sys.exit(0)

    if args.fix:
        print(f"\n❌ Found {len(all_issues)} issue(s). Running cleanup...")
        print()
        success = fix_env(effective_config) if effective_config is not None else fix_env()
        if success:
            print("\n✅ Environment is now clean")
            sys.exit(0)
        else:
            print("\n❌ Cleanup incomplete")
            sys.exit(2)
    else:
        quoted_cfg = shlex.quote(str(resolved_config))
        print(f"❌ Found {len(all_issues)} issue(s)")
        print("\nCleanup with:")
        if effective_config is not None:
            print(f"  python scripts/check_openclaw_env.py --config {quoted_cfg} --fix")
        else:
            print("  python scripts/check_openclaw_env.py --fix")
        print("  or manually:")
        print("    openclaw agents delete claweval-<task_id> --force")
        if fs_issues:
            print("    Review each reported path. Wildcards can delete active config links.")
        print("    pkill -f mock_services")
        print("    docker rm -f $(docker container ls -aq --filter label=app=claw-eval)")
        sys.exit(1)


def _report_stdout_failure(what: str, error: OSError) -> int:
    """Report a failed stdout write and keep shutdown from raising again."""
    try:
        sys.stderr.write("error: cannot write %s: %s\n" % (what, error))
        sys.stderr.flush()
    except (AttributeError, OSError, ValueError):
        pass
    # Python flushes stdout and stderr at shutdown; point both at devnull so
    # a closed pipe cannot raise again and change the exit status.
    for stream in (sys.stdout, sys.stderr):
        try:
            with open(os.devnull, "wb") as devnull:
                os.dup2(devnull.fileno(), stream.fileno())
        except (AttributeError, OSError, ValueError):
            pass
    return 1


def _run_cli() -> int:
    """Run main() and report closed or failed stdout writes with status 1."""
    pending = None
    try:
        main()
    except OSError as error:
        if error.errno == errno.EPIPE or (os.name == "nt" and error.errno == errno.EINVAL and error.filename is None):
            return _report_stdout_failure("openclaw environment report", error)
        raise
    except SystemExit as error:
        pending = error
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except (OSError, ValueError) as error:
            return _report_stdout_failure("openclaw environment report", error)
    if pending is not None:
        raise pending
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_cli())
