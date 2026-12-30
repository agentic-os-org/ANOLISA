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

"""Shared globals and helpers for ce_runner modules.

All modules (run_task, agent, parallel, sandbox) import from here to avoid
circular import issues.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import stat
import subprocess
import sys
import threading
import unicodedata
from collections import deque
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable

from .json_validation import loads_for_rewrite
from .mcp_names import mock_mcp_name, sandbox_mcp_name  # noqa: F401 (re-export)

# ── Proxy bypass ─────────────────────────────────────────────────────────────
# ce-runner only talks to localhost (gateway, mock services, sandbox bridge).
# If ALL_PROXY / HTTP_PROXY point to a SOCKS proxy and ``socksio`` is not
# installed, httpx raises ImportError on *every* request — silently breaking
# gateway health checks, mock-service resets, etc.
# Safest fix: strip proxy env vars at import time.
for _env_key in ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy",
                 "HTTPS_PROXY", "https_proxy"):
    os.environ.pop(_env_key, None)
for _env_key in ("NO_PROXY", "no_proxy"):
    _existing = os.environ.get(_env_key, "")
    if "127.0.0.1" not in _existing:
        os.environ[_env_key] = (
            f"{_existing},127.0.0.1,localhost,::1" if _existing
            else "127.0.0.1,localhost,::1"
        )

# ── Paths ────────────────────────────────────────────────────────────────────

# Repo root is two levels up from src/ce_runner/.
_REPO_DIR = Path(__file__).resolve().parent.parent.parent

# Use the current Python interpreter for ``python -m`` subprocess invocations.
_PYTHON = sys.executable

_SCRIPTS_DIR = str(_REPO_DIR / "scripts")

# Default agent timeout (seconds). Applied to both the CLI subprocess wall
# (proc_timeout = timeout + 60) and the multimodal HTTP API call
# (api_timeout = timeout + 60). Override via the --timeout CLI flag.
DEFAULT_AGENT_TIMEOUT_S = 600

# Upper bound guaranteed to fit in socket timeouts (32-bit ms on Windows) and
# threading.Event.wait() across platforms without raising OverflowError.
MAX_ENV_TIMEOUT_S = min(1_000_000.0, float(threading.TIMEOUT_MAX))


def parse_positive_float_env(
    name: str,
    default: float,
    *,
    max_value: float | None = MAX_ENV_TIMEOUT_S,
) -> float:
    """Parse a finite positive float from env var *name*, falling back to *default*."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        log(f"[WARNING] Invalid {name}={raw!r}; falling back to default {default}")
        return default
    if not math.isfinite(value) or value <= 0 or (max_value is not None and value > max_value):
        bound = f" and <= {max_value:g}" if max_value is not None else ""
        log(
            f"[WARNING] Invalid {name}={raw!r} "
            f"(must be a finite number > 0{bound}); falling back to default {default}"
        )
        return default
    return value


def parse_nonnegative_int_env(name: str, default: int) -> int:
    """Parse an integer >= 0 from env var *name*, falling back to *default*."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        log(f"[WARNING] Invalid {name}={raw!r}; falling back to default {default}")
        return default
    if value < 0:
        log(
            f"[WARNING] Invalid {name}={raw!r} (must be an integer >= 0); "
            f"falling back to default {default}"
        )
        return default
    return value


def _platform_separators() -> tuple[str, ...]:
    return tuple(sep for sep in (os.sep, os.altsep) if sep)


def _has_control_chars(value: str) -> bool:
    """Return True if *value* contains any Unicode Cc control character."""
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _valid_home(value: str) -> bool:
    if not value.strip() or _has_control_chars(value):
        return False
    path = PureWindowsPath(value) if os.name == "nt" else PurePosixPath(value)
    # PureWindowsPath.is_absolute() accepts a UNC prefix without a server or share.
    if path.drive.startswith("\\\\") and (not path.root or "" in path.drive[2:].split("\\")):
        return False
    return path.is_absolute()


def _is_current_user_tilde(raw: str) -> bool:
    return raw == "~" or any(raw.startswith(f"~{sep}") for sep in _platform_separators())


def _has_available_home(raw: str = "~") -> bool:
    """Return True when the home directory referenced by leading ``~`` is usable."""
    is_current = _is_current_user_tilde(raw)
    if os.name == "nt":
        if not is_current:
            return False
        if "USERPROFILE" in os.environ:
            return _valid_home(os.environ["USERPROFILE"])
        if "HOMEPATH" in os.environ:
            drive = os.environ.get("HOMEDRIVE", "")
            if _has_control_chars(drive):
                return False
            return _valid_home(os.path.join(drive, os.environ["HOMEPATH"]))
        return _valid_home(os.environ.get("HOME", ""))
    if is_current and "HOME" in os.environ:
        return _valid_home(os.environ["HOME"])
    try:
        import pwd

        if is_current:
            getuid, getpwuid = getattr(os, "getuid", None), getattr(pwd, "getpwuid", None)
            return callable(getuid) and callable(getpwuid) and _valid_home(getpwuid(getuid()).pw_dir)
        username = raw[1:].partition("/")[0]
        getpwnam = getattr(pwd, "getpwnam", None)
        return callable(getpwnam) and _valid_home(getpwnam(username).pw_dir)
    except (ImportError, KeyError, AttributeError):
        return False


def _expand_common_path(path: object, *, label: str) -> str:
    """Validate and expand *path* without trimming literal spaces."""
    if not isinstance(path, (str, os.PathLike)):
        raise ValueError(f"{label} must be a non-empty path")
    raw = os.fspath(path)
    if not isinstance(raw, str):
        raise ValueError(f"{label} must be a non-empty string path")
    if _has_control_chars(raw):
        raise ValueError(f"{label} must not contain control characters")
    if not raw.strip():
        raise ValueError(f"{label} must not be blank")
    if raw.startswith("~"):
        if not _is_current_user_tilde(raw) and (os.name == "nt" or raw.startswith("~\\")):
            candidate = Path(raw)
            return str(Path.cwd() / candidate) if str(candidate).startswith("~") else raw
        if not _has_available_home(raw):
            raise ValueError(f"cannot expand home directory in {label} ({raw!r}): home directory is unavailable")
        try:
            expanded = os.path.expanduser(raw)
        except RuntimeError as exc:
            raise ValueError(
                f"cannot expand home directory in {label} ({raw!r}): home directory is unavailable"
            ) from exc
        if expanded.startswith("~"):
            home_env = os.environ.get("HOME", "")
            if os.name == "nt" and _valid_home(home_env) and _is_current_user_tilde(raw):
                suffix = raw[2:].lstrip("/\\") if len(raw) > 1 else ""
                return str(Path(home_env) / suffix if suffix else Path(home_env))
            raise ValueError(f"cannot expand home directory in {label} ({raw!r}): home directory is unavailable")
        if not _valid_home(expanded):
            raise ValueError(f"cannot expand home directory in {label} ({raw!r}): home directory is unavailable")
        return expanded
    resolved = Path(raw)
    if not resolved.is_absolute() and resolved.parts and resolved.parts[0].startswith("~"):
        return str(Path.cwd() / resolved)
    return raw


def _is_dir_entry(path: Path, st: os.stat_result) -> bool:
    return stat.S_ISDIR(st.st_mode) or (stat.S_ISLNK(st.st_mode) and path.is_dir())


def _check_missing_ancestors(path: Path, *, label: str) -> None:
    for ancestor in path.parents:
        try:
            anc_st = os.lstat(ancestor)
        except FileNotFoundError:
            continue
        except NotADirectoryError as exc:
            raise ValueError(f"{label} has a non-directory ancestor: {ancestor}") from exc
        except OSError as exc:
            raise ValueError(f"invalid {label} {path}: {exc}") from exc
        if not _is_dir_entry(ancestor, anc_st):
            raise ValueError(f"{label} has a non-directory ancestor: {ancestor}")
        break


def _validate_config_file_target(
    path: Path, *, label: str, raw: object = None, must_exist: bool = False
) -> Path:
    """Reject directory targets, broken symlinks, non-regular files, and bad ancestors."""
    seps = _platform_separators()
    raw_text = os.fsdecode(os.fspath(raw)) if isinstance(raw, (str, os.PathLike)) else str(path)
    if (
        raw_text.endswith(seps)
        or raw_text in ("~", ".", "..")
        or any(raw_text.endswith((f"{s}.", f"{s}..")) for s in seps)
    ):
        raise ValueError(f"{label} is a directory, not a file: {raw_text}")
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        _check_missing_ancestors(path, label=label)
        if must_exist:
            raise FileNotFoundError(f"{label} not found: {path}") from exc
        return path
    except NotADirectoryError as exc:
        raise ValueError(f"{label} has a non-directory ancestor: {path}") from exc
    except OSError as exc:
        raise ValueError(f"invalid {label} {path}: {exc}") from exc
    target_st = st
    if stat.S_ISLNK(st.st_mode):
        try:
            target_st = os.stat(path)
        except FileNotFoundError as exc:
            raise ValueError(f"{label} is a broken symlink: {path}") from exc
        except OSError as exc:
            raise ValueError(f"invalid {label} {path}: {exc}") from exc
    if stat.S_ISDIR(target_st.st_mode):
        raise ValueError(f"{label} is a directory, not a file: {path}")
    if not stat.S_ISREG(target_st.st_mode):
        raise ValueError(f"{label} must be a regular file: {path}")
    return path


def _resolve_env_or_home_path(env_var: str, default_rel: str) -> str:
    raw_env = os.environ.get(env_var)
    if raw_env is not None:
        if _has_control_chars(raw_env):
            raise ValueError(f"{env_var} must not contain control characters")
        if raw_env.strip():
            return _expand_common_path(raw_env, label=env_var)
    return str(Path(_expand_common_path(default_rel, label=env_var)))


def _default_openclaw_config() -> str:
    """Resolve openclaw config path: env var > ~/.openclaw/openclaw.json."""
    return _resolve_env_or_home_path("OPENCLAW_CONFIG", "~/.openclaw/openclaw.json")


def _default_sessions_dir() -> str:
    """Resolve sessions dir: env var > ~/.openclaw/agents/main/sessions."""
    return _resolve_env_or_home_path("OPENCLAW_SESSIONS_DIR", "~/.openclaw/agents/main/sessions")


def _resolve_openclaw_config_path() -> str:
    """Resolve OpenClaw config path dynamically: override > env > ~/.openclaw."""
    if OPENCLAW_CONFIG is not None and OPENCLAW_CONFIG != _INITIAL_OPENCLAW_CONFIG:
        if not isinstance(OPENCLAW_CONFIG, (str, os.PathLike)):
            raise ValueError("OPENCLAW_CONFIG must be a non-empty path")
        raw = os.fspath(OPENCLAW_CONFIG)
        if not isinstance(raw, str):
            raise ValueError("OPENCLAW_CONFIG must be a non-empty string path")
        if _has_control_chars(raw):
            raise ValueError("OPENCLAW_CONFIG must not contain control characters")
        if raw.strip():
            return _expand_common_path(raw, label="OPENCLAW_CONFIG")
    return _default_openclaw_config()


def _safe_initial_path(resolver: Callable[[], str]) -> str:
    try:
        return resolver()
    except ValueError:
        return ""


OPENCLAW_CONFIG = _safe_initial_path(_default_openclaw_config)
_INITIAL_OPENCLAW_CONFIG = OPENCLAW_CONFIG
SESSIONS_DIR = _safe_initial_path(_default_sessions_dir)

RESET_PATHS = {
    9100: "/gmail/reset",
    9101: "/calendar/reset",
    9102: "/todo/reset",
    9103: "/contacts/reset",
    9104: "/finance/reset",
    9105: "/notes/reset",
    9106: "/kb/reset",
    9107: "/helpdesk/reset",
    9108: "/inventory/reset",
    9109: "/rss/reset",
    9110: "/crm/reset",
    9111: "/config/reset",
    9112: "/scheduler/reset",
    9113: "/web/reset",
    9114: "/web_real/reset",
    9115: "/documents/reset",
    9116: "/ocr/reset",
}


def validate_task_id(task_id: object) -> str:
    """Validate a single-segment, path-safe task ID without surrounding whitespace.

    Rejects non-strings, blank values, leading/trailing whitespace, control
    characters, path separators, drive/colon prefixes, and leading dots
    (``"."``, ``".."``, ``".hidden"``) so task-derived agent workspaces,
    batch metadata, grader lookups, and trace/snapshot filenames share one
    exact identity and stay within their expected directories.
    """
    if not isinstance(task_id, str):
        raise ValueError("expected a nonempty string task_id")
    if _has_control_chars(task_id):
        raise ValueError(
            f"Invalid task_id {task_id!r}: control characters are not allowed"
        )
    if not task_id.strip():
        raise ValueError("expected a nonempty string task_id")
    if task_id != task_id.strip():
        raise ValueError(
            f"Invalid task_id {task_id!r}: leading or trailing whitespace is not allowed"
        )
    if "/" in task_id or "\\" in task_id:
        raise ValueError(
            f"Invalid task_id {task_id!r}: path separators are not allowed"
        )
    win_path = PureWindowsPath(task_id)
    posix_path = PurePosixPath(task_id)
    if (
        task_id.startswith(".")
        or ":" in task_id
        or win_path.drive
        or win_path.root
        or win_path.is_absolute()
        or posix_path.root
        or posix_path.is_absolute()
        or len(posix_path.parts) != 1
        or len(win_path.parts) != 1
    ):
        raise ValueError(
            f"Invalid task_id {task_id!r}: must be a single path-safe identifier"
        )
    return task_id


def task_grader_path(directory: Path, task_id: str) -> Path:
    """Follow the pinned registry's ID-first lookup, including renamed folders."""
    grader = directory.parent / validate_task_id(task_id) / "grader.py"
    if not grader.exists():
        grader = directory / "grader.py"
    return grader


def _peer_grader_ids(source: bytes) -> list[str]:
    """Find pinned task-to-task grader references in a grader source file."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, UnicodeDecodeError):
        return []
    peer_ids: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            name = func.id
        elif isinstance(func, ast.Attribute):
            name = func.attr
        else:
            continue
        if name != "load_peer_grader":
            continue
        arg = node.args[0] if node.args else None
        if arg is None:
            for keyword in node.keywords:
                if keyword.arg == "task_id":
                    arg = keyword.value
                    break
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            if arg.value not in peer_ids:
                peer_ids.append(arg.value)
    return peer_ids


def _grader_digest(directory: Path, source: bytes) -> str:
    own = hashlib.sha256(source).hexdigest()
    peers = _peer_grader_ids(source)
    if not peers:
        return own
    # Older workers hashed these siblings but could execute a different
    # installed copy. Their retained grades cannot attest which one ran.
    parts = ["selected-peer-root-v1", own]
    # Keep direct peers in their original order, then follow literal calls
    # in their sources. Shared dependencies and cycles need only one visit.
    pending = deque(peers)
    seen: set[str] = set()
    while pending:
        peer_id = pending.popleft()
        if peer_id in seen:
            continue
        seen.add(peer_id)
        try:
            safe_peer = validate_task_id(peer_id)
        except ValueError:
            peer_digest = "invalid"
        else:
            peer_path = directory.parent / safe_peer / "grader.py"
            try:
                if peer_path.is_file():
                    peer_source = peer_path.read_bytes()
                    peer_digest = hashlib.sha256(peer_source).hexdigest()
                    pending.extend(_peer_grader_ids(peer_source))
                else:
                    peer_digest = "missing"
            except OSError:
                peer_digest = "missing"
        parts.append(f"{peer_id}:{peer_digest}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def task_grader_digest(
    directory: Path, task_id: str, *, source: bytes | None = None
) -> str | None:
    if source is None:
        grader = task_grader_path(directory, task_id)
        if not grader.is_file():
            return None
        with grader.open("rb") as stream:
            source = stream.read()
    return _grader_digest(directory, source)


def task_agent_id(task_id: str) -> str:
    """Return the openclaw agent ID for a claw-eval task.

    openclaw normalises agent IDs to lowercase internally, so we return
    lowercase directly to avoid duplicate entries in the config.
    """
    safe_task_id = validate_task_id(task_id)
    return f"claweval-{safe_task_id}".lower()


def _agent_sessions_dir(agent_id: str) -> str:
    """Return the sessions directory for a given agent.

    openclaw normalises agent IDs to lowercase internally, so we must
    match that when resolving the filesystem path.
    """
    state_dir = Path(_resolve_openclaw_config_path()).parent
    return str(state_dir / "agents" / agent_id.lower() / "sessions")


# ── Helpers ──────────────────────────────────────────────────────────────────

# Optional file sink for ``log()`` so batch runs leave a self-contained debug
# log alongside their trace dir. Activated via ``attach_log_file(path)``.
_log_file = None  # type: ignore[var-annotated]
_log_lock = threading.Lock()


def _validate_log_file_target(path: str | Path) -> Path:
    """Validate *path* for ``attach_log_file``, rejecting symlinks and non-files."""
    expanded = _expand_common_path(path, label="log_path")
    target = Path(expanded)
    try:
        if stat.S_ISLNK(os.lstat(target).st_mode):
            raise ValueError(f"log_path must not be a symlink: {target}")
    except FileNotFoundError:
        pass
    except NotADirectoryError as exc:
        raise ValueError(f"log_path has a non-directory ancestor: {target}") from exc
    except OSError as exc:
        raise ValueError(f"invalid log_path {target}: {exc}") from exc
    return _validate_config_file_target(target, label="log_path", raw=path, must_exist=False)


def _open_log_file(target: Path):
    """Open *target* in UTF-8 line-buffered append mode without following symlinks."""
    import errno

    if hasattr(os, "O_NOFOLLOW"):
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
        try:
            fd = os.open(str(target), flags, 0o666)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"log_path must not be a symlink: {target}") from exc
            raise
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f"log_path must be a regular file: {target}")
            return os.fdopen(fd, "a", buffering=1, encoding="utf-8")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
    return open(target, "a", buffering=1, encoding="utf-8")


def _close_log_sink(sink: Any) -> None:
    """Write the closing banner and always close *sink*."""
    try:
        try:
            sink.write(
                f"=== batch.log closed at "
                f"{datetime.now().isoformat(timespec='seconds')} ===\n"
            )
            sink.flush()
        finally:
            sink.close()
    except Exception:
        pass


def attach_log_file(path: str | Path) -> None:
    """Mirror every subsequent :func:`log` call to ``path`` (append mode).

    Each line gets a wall-clock timestamp prefix so log replays line up with
    the trace events. Calling this when a sink is already attached atomically
    rotates to the new file under ``_log_lock``.

    Raises ``ValueError`` for invalid, blank, control-character, directory,
    symlink, or non-regular targets before modifying filesystem state or
    detaching an existing sink.
    """
    global _log_file
    target = _validate_log_file_target(path)
    with _log_lock:
        old_sink = _log_file
        _log_file = None
        if old_sink is not None:
            _close_log_sink(old_sink)
        try:
            parent = target.parent
            if str(parent):
                os.makedirs(parent, exist_ok=True)
            new_sink = _open_log_file(target)
            try:
                new_sink.write(
                    f"\n=== batch.log opened at "
                    f"{datetime.now().isoformat(timespec='seconds')} ===\n"
                )
                new_sink.flush()
            except BaseException:
                try:
                    new_sink.close()
                except Exception:
                    pass
                raise
            _log_file = new_sink
        except ValueError:
            raise
        except OSError as exc:
            print(f"[WARNING] attach_log_file({target}) failed: {exc}", flush=True)
            _log_file = None


def detach_log_file() -> None:
    """Stop mirroring ``log`` to file and close the current sink (if any)."""
    global _log_file
    with _log_lock:
        sink = _log_file
        _log_file = None
        if sink is not None:
            _close_log_sink(sink)


def log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    with _log_lock:
        sink = _log_file
        if sink is not None:
            try:
                sink.write(f"{line}\n")
            except Exception:
                pass


_CONFIG_INIT_TIMEOUT = 60


def _validate_positive_timeout(timeout: object, *, label: str = "timeout") -> int | float:
    """Validate that *timeout* is a finite positive non-bool number within bounds."""
    err = f"{label} must be a finite number > 0 and <= {MAX_ENV_TIMEOUT_S:g}, got {timeout!r}"
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError(err)
    try:
        numeric = float(timeout)
    except OverflowError as exc:
        raise ValueError(err) from exc
    if not math.isfinite(numeric) or numeric <= 0 or numeric > MAX_ENV_TIMEOUT_S:
        raise ValueError(err)
    return timeout


def init_config_defaults(config_path: str | Path | None = None, *, timeout: float = _CONFIG_INIT_TIMEOUT):
    """Initialize openclaw config with ce-runner defaults.

    Sets contextWindow=256000, reserveTokensFloor=40000 (or CE_RESERVE_TOKENS),
    disables heartbeat, and sets temperature=0. Idempotent — safe to call
    multiple times.

    When *config_path* is provided, passes it to ``configure_openclaw.py``
    via ``--config`` so defaults are written to that file instead of falling
    back to ``$OPENCLAW_CONFIG`` or ``~/.openclaw/openclaw.json``.
    """
    validated_timeout = _validate_positive_timeout(timeout, label="timeout")
    if config_path is not None:
        target_str = _expand_common_path(config_path, label="config_path")
        _validate_config_file_target(
            Path(target_str),
            label="config_path",
            raw=config_path,
            must_exist=False,
        )
    else:
        target_str = _resolve_openclaw_config_path()
        _validate_config_file_target(
            Path(target_str), label="OPENCLAW_CONFIG", must_exist=False
        )
    script = os.path.join(_SCRIPTS_DIR, "configure_openclaw.py")
    if not os.path.exists(script):
        log(f"[WARNING] Config init script not found: {script}")
        return
    try:
        result = subprocess.run(
            [_PYTHON, script, f"--config={target_str}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=validated_timeout,
        )
    except subprocess.TimeoutExpired:
        log(f"[WARNING] OpenClaw defaults init timed out after {validated_timeout}s")
        return
    if result.returncode != 0:
        reason = (result.stderr.strip().splitlines() or ["no error output"])[-1]
        log(f"[WARNING] OpenClaw defaults were not applied: {reason}")


def _load_yaml_mapping(path: str, *, allow_empty: bool = False) -> dict:
    from .yaml_validation import DuplicateKeyError, load_yaml_unique

    with open(path, encoding="utf-8") as f:
        try:
            value = load_yaml_unique(f)
        except DuplicateKeyError as exc:
            raise DuplicateKeyError(f"YAML file {path}: {exc}") from None
        except RecursionError:
            raise ValueError(f"YAML file {path} is nested too deeply to load") from None
    if value is None and allow_empty:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"YAML file {path} must contain a mapping, got {type(value).__name__}")
    return value


def load_task_yaml(task_yaml: str) -> dict:
    return _load_yaml_mapping(task_yaml)


def resolve_cli_path(
    path: str | Path | None, *, label: str = "path"
) -> str | None:
    """Validate and expand leading ``~`` for an optional CLI path argument."""
    if path is None:
        return None
    return _expand_common_path(path, label=label)


def resolve_config_file_path(config_path: str | Path | None) -> str | None:
    """Validate and expand leading ``~`` for an optional ``--config`` path."""
    return resolve_cli_path(config_path, label="config path")


def validate_task_dir_name(name: object) -> str:
    """Validate a single-segment task directory name under ``--tasks-dir``."""
    if not isinstance(name, str):
        raise ValueError("task name must be a non-empty string")
    if _has_control_chars(name):
        raise ValueError(f"Invalid task name {name!r}: control characters are not allowed")
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("task name must not be blank")
    if "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"Invalid task name {name!r}: path separators are not allowed")
    win_path, posix_path = PureWindowsPath(cleaned), PurePosixPath(cleaned)
    if (
        cleaned in (".", "..")
        or win_path.drive
        or win_path.root
        or win_path.is_absolute()
        or posix_path.root
        or posix_path.is_absolute()
        or len(posix_path.parts) != 1
        or len(win_path.parts) != 1
    ):
        raise ValueError(f"Invalid task name {name!r}: must be a single directory name")
    return cleaned


def _resolve_path_within_root(
    resolved_root: Path, candidate: Path, *, label: str
) -> Path:
    """Resolve *candidate* and verify it stays strictly within *resolved_root*."""
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError:
        try:
            fallback = candidate.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise ValueError(
                f"{label} cannot be resolved: {candidate}: {exc}"
            ) from exc
        if fallback == resolved_root or not fallback.is_relative_to(resolved_root):
            raise ValueError(
                f"{label} escapes tasks root {resolved_root}: {candidate}"
            ) from None
        raise
    except (OSError, RuntimeError) as exc:
        raise ValueError(
            f"{label} cannot be resolved: {candidate}: {exc}"
        ) from exc

    if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
        raise ValueError(
            f"{label} escapes tasks root {resolved_root}: {candidate}"
        )
    return resolved


def resolve_task_paths_within_root(
    tasks_root: str | Path, task_dir: str | Path
) -> tuple[Path, Path]:
    """Validate that resolved *task_dir* and ``task.yaml`` stay under *tasks_root*.

    Returns ``(resolved_task_dir, resolved_task_yaml)``. Raises :class:`ValueError`
    when *tasks_root* cannot be resolved or when *task_dir* or ``task.yaml``
    cannot be resolved or escapes *tasks_root* (including symlink escapes or
    resolving to *tasks_root* itself). Raises :class:`FileNotFoundError` when an
    in-root task directory or ``task.yaml`` is missing or has the wrong file type.
    """
    try:
        resolved_root = Path(tasks_root).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(
            f"Tasks directory cannot be resolved: {tasks_root}: {exc}"
        ) from exc
    if not resolved_root.is_dir():
        raise ValueError(f"Tasks directory is not a directory: {tasks_root}")

    task_dir_path = Path(task_dir)
    resolved_task_dir = _resolve_path_within_root(
        resolved_root, task_dir_path, label="Task directory"
    )
    if not resolved_task_dir.is_dir():
        raise FileNotFoundError(f"Task directory not found: {task_dir}")

    task_yaml_path = task_dir_path / "task.yaml"
    resolved_task_yaml = _resolve_path_within_root(
        resolved_root, task_yaml_path, label="Task YAML"
    )
    if not resolved_task_yaml.is_file():
        raise FileNotFoundError(f"Task YAML not found: {task_yaml_path}")

    return resolved_task_dir, resolved_task_yaml


def load_config(config_path: str | Path | None) -> dict:
    """Load judge/model config from yaml file."""
    if config_path is None:
        return {}
    resolved = resolve_config_file_path(config_path)
    assert resolved is not None
    target = _validate_config_file_target(
        Path(resolved), label="config path", raw=config_path, must_exist=False
    )
    if not os.path.exists(target):
        return {}
    return _load_yaml_mapping(str(target), allow_empty=True)


def clean_config_value(value: object) -> str:
    """Return a trimmed scalar config value, or ``""`` when unset or blank."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return ""
        return str(value).strip()
    return ""


def first_nonblank_config(*values: object) -> str:
    """Return the first non-blank trimmed config value, or ``""``."""
    for value in values:
        cleaned = clean_config_value(value)
        if cleaned:
            return cleaned
    return ""


def require_valid_config(config_path: str | Path | None,
                         judge_config: dict,
                         model_config: dict) -> None:
    """Fail-fast guard against silently running with an incomplete config.

    Both ``run_single`` and ``run_batch`` previously fell back to env vars
    and merely warned when fields were missing, which let half-populated
    configs cause downstream errors (401 from judge/model API, blanket 0.0
    scores, ...). This helper aborts early with an actionable message.
    """
    errors: list[str] = []
    resolved_config: str | None = None

    if config_path is not None:
        try:
            resolved_config = resolve_config_file_path(config_path)
            assert resolved_config is not None
            _validate_config_file_target(
                Path(resolved_config), label="config path", raw=config_path, must_exist=False
            )
        except ValueError as exc:
            errors.append(f"Invalid --config path: {exc}")
        else:
            if not os.path.exists(resolved_config):
                errors.append(f"Config file not found: {resolved_config}")
            elif not os.path.isfile(resolved_config):
                errors.append(f"Config path is not a file: {resolved_config}")

    if config_path is None and not (
        clean_config_value(os.environ.get("JUDGE_API_KEY"))
        and clean_config_value(os.environ.get("MODEL_API_KEY"))
    ):
        errors.append(
            "No --config given and JUDGE_API_KEY/MODEL_API_KEY env vars are not both set"
        )

    judge_missing = [k for k, v in {
        "api_key": judge_config.get("api_key"),
        "base_url": judge_config.get("base_url"),
        "model": judge_config.get("model"),
    }.items() if not clean_config_value(v)]
    if judge_missing:
        errors.append(
            f"Judge config missing: {', '.join(judge_missing)} "
            f"(set in {resolved_config or 'config.yaml'} or env "
            f"JUDGE_API_KEY/JUDGE_BASE_URL/JUDGE_MODEL_ID)"
        )

    model_missing = [k for k, v in {
        "api_key": model_config.get("api_key"),
        "base_url": model_config.get("base_url"),
        "model_id": model_config.get("model_id"),
    }.items() if not clean_config_value(v)]
    if model_missing:
        errors.append(
            f"Model config missing: {', '.join(model_missing)} "
            f"(set in {resolved_config or 'config.yaml'} or env "
            f"MODEL_API_KEY/MODEL_BASE_URL/MODEL_ID)"
        )

    if errors:
        for e in errors:
            log(f"[ERROR] {e}")
        log("[ERROR] Refusing to run with incomplete config. "
            "Pass --config <path> with judge+model sections or export the env vars.")
        sys.exit(1)


def is_sandbox_task(task_yaml: str) -> bool:
    """Check if a task requires sandbox execution (has sandbox_files)."""
    task = load_task_yaml(task_yaml)
    return bool(task.get("sandbox_files"))


# ── Trace directory helpers ──────────────────────────────────────────────────

def validate_trace_prefix(prefix: object) -> str:
    """Validate and trim a single-segment trace directory prefix.

    Rejects non-strings, blank values, path separators, drive/root prefixes,
    dot-prefixed hidden names (``"."``, ``".."``, ``".hidden"``), and control
    characters so :func:`make_trace_dir` always creates a direct child of
    ``claw-eval/traces``.
    """
    if not isinstance(prefix, str):
        raise ValueError("trace prefix must be a non-empty string")
    if _has_control_chars(prefix):
        raise ValueError(
            f"Invalid trace prefix {prefix!r}: control characters are not allowed"
        )
    cleaned = prefix.strip()
    if not cleaned:
        raise ValueError("trace prefix must not be blank")
    if "/" in cleaned or "\\" in cleaned:
        raise ValueError(
            f"Invalid trace prefix {prefix!r}: path separators are not allowed"
        )
    win_path = PureWindowsPath(cleaned)
    posix_path = PurePosixPath(cleaned)
    if (
        cleaned.startswith(".")
        or win_path.drive
        or win_path.root
        or win_path.is_absolute()
        or posix_path.root
        or posix_path.is_absolute()
        or len(posix_path.parts) != 1
        or len(win_path.parts) != 1
    ):
        raise ValueError(
            f"Invalid trace prefix {prefix!r}: must be a single directory name prefix"
        )
    return cleaned


def make_trace_dir(prefix: str = "openclaw") -> str:
    """Create an independent trace directory with a readable timestamp prefix.

    A unique suffix keeps repeated or concurrent runs from sharing output files.
    """
    import tempfile
    from datetime import datetime

    safe_prefix = validate_trace_prefix(prefix)
    ts = datetime.now().strftime("%y-%m-%d-%H-%M")
    trace_root = _REPO_DIR / "claw-eval" / "traces"
    trace_root.mkdir(parents=True, exist_ok=True)
    created = Path(tempfile.mkdtemp(prefix=f"{safe_prefix}_{ts}-", dir=trace_root))
    if created.resolve().parent != trace_root.resolve():
        try:
            created.rmdir()
        except OSError:
            pass
        raise ValueError(
            f"Invalid trace prefix {prefix!r}: resolved path escapes {trace_root}"
        )
    return str(created)


def load_config_for_update(config_path: str | Path) -> Any:
    """Read an OpenClaw config that will be written back.

    Raises ValueError if a number would change or a repeated key would lose a
    value when rewritten, following the rules of ``scripts/configure_openclaw.py``.
    That script runs standalone, so it keeps its own copy. The message does not
    repeat the number or the key.
    """
    with open(config_path, encoding="utf-8-sig") as f:
        try:
            return loads_for_rewrite(f.read())
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise
        except RecursionError:
            raise ValueError(
                f"cannot update OpenClaw config {config_path}: it is nested too deeply to rewrite"
            ) from None
        except ValueError as exc:
            raise ValueError(f"cannot update OpenClaw config {config_path}: {exc}") from None


def _stage_config_temp(
    config_dir: str,
    payload: bytes,
    *,
    suffix: str,
    mode: int | None = None,
    strict_mode: bool = False,
) -> str:
    """Write and fsync *payload* into a sibling temp file, returning its path."""
    import tempfile

    fd, tmp_path = tempfile.mkstemp(
        prefix=".openclaw-cfg-", suffix=suffix, dir=config_dir
    )
    try:
        try:
            stream = os.fdopen(fd, "wb")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                if strict_mode:
                    raise
        return tmp_path
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def atomic_write_config(config_path: str | Path, config: dict) -> None:
    """Atomically write *config* as JSON to *config_path*.

    Uses write-to-tempfile + os.replace() so the gateway's chokidar watcher
    never observes a half-written file (which would trigger last-known-good
    recovery and clobber our changes).

    Preserves symlinks and existing permission bits, commits the primary file
    first, and only after primary replacement succeeds atomically refreshes
    ``.last-good`` and ``.bak`` at ``0o600`` to prevent stale backup recovery.

    Raises ValueError for NaN, Infinity, lone UTF-8 surrogates, or nesting too
    deep to serialize before creating directories or temp files.
    """
    link_path = _validate_config_file_target(
        Path(_expand_common_path(config_path, label="config_path")),
        label="config_path",
        raw=config_path,
        must_exist=False,
    )
    try:
        data = json.dumps(config, indent=2, ensure_ascii=False, allow_nan=False)
    except RecursionError:
        raise ValueError(
            f"cannot write OpenClaw config {config_path}: it is nested too deeply to serialize"
        ) from None
    try:
        payload = (data + "\n").encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(
            f"cannot write OpenClaw config {config_path}: payload contains invalid UTF-8 surrogates"
        ) from None

    target = link_path.resolve()
    target_str = str(target)
    config_dir = str(target.parent)
    os.makedirs(config_dir, exist_ok=True)
    existing_mode: int | None = None
    try:
        existing_mode = stat.S_IMODE(target.stat().st_mode)
    except OSError:
        pass

    tmp_path: str | None = _stage_config_temp(
        config_dir,
        payload,
        suffix=".tmp",
        mode=existing_mode,
        strict_mode=False,
    )
    try:
        os.replace(tmp_path, target_str)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    for suffix in (".last-good", ".bak"):
        backup_path = target_str + suffix
        bak_tmp: str | None = None
        try:
            bak_tmp = _stage_config_temp(
                config_dir,
                payload,
                suffix=".bak.tmp",
                mode=0o600,
                strict_mode=True,
            )
            os.replace(bak_tmp, backup_path)
            bak_tmp = None
        except OSError:
            pass
        finally:
            if bak_tmp is not None:
                try:
                    os.unlink(bak_tmp)
                except OSError:
                    pass
