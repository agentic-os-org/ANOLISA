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

"""Legacy skill generator — now a no-op.

Previously generated TOOLS.md + mcporter configs to let agents call MCP tools
via ``exec`` + ``mcporter call``.  Since the always-sandbox refactor, agents
use the gateway's native MCP bridge (tools.allow with serverKey__toolName),
so TOOLS.md / mcporter are no longer needed.

The public API is kept as stubs so existing callers don't break.
"""

from __future__ import annotations

import logging
import os
import stat
import unicodedata
from pathlib import Path, PurePosixPath, PureWindowsPath


logger = logging.getLogger(__name__)


def _has_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def _platform_separators() -> tuple[str, ...]:
    return tuple(s for s in (os.sep, os.altsep) if s)


def _is_current_user_tilde(raw: str) -> bool:
    return raw == "~" or any(raw.startswith(f"~{sep}") for sep in _platform_separators())


def _valid_home(value: str) -> bool:
    if not value.strip() or _has_control_chars(value):
        return False
    path = PureWindowsPath(value) if os.name == "nt" else PurePosixPath(value)
    # PureWindowsPath.is_absolute() accepts a UNC prefix without a server or share.
    if path.drive.startswith("\\\\") and (not path.root or "" in path.drive[2:].split("\\")):
        return False
    return path.is_absolute()


def _is_bare_home_target(raw: str) -> bool:
    return raw == "~" or (
        os.name != "nt" and raw.startswith("~") and not raw.startswith("~\\") and "/" not in raw
    )


def _has_available_home(raw: str = "~") -> bool:
    """Return True when the home directory referenced by *raw* is usable."""
    if not _is_current_user_tilde(raw):
        if os.name == "nt" or raw.startswith("~\\"):
            return False
        try:
            import pwd

            getpwnam = getattr(pwd, "getpwnam", None)
            return callable(getpwnam) and _valid_home(getpwnam(raw[1:].split("/", 1)[0]).pw_dir)
        except (ImportError, KeyError, AttributeError):
            return False
    for key in (("USERPROFILE", "HOMEPATH", "HOME") if os.name == "nt" else ("HOME",)):
        if key in os.environ:
            val = os.environ[key]
            if key == "HOMEPATH":
                drive = os.environ.get("HOMEDRIVE", "")
                if _has_control_chars(drive):
                    return False
                val = os.path.join(drive, val)
            if not _valid_home(val):
                return False
            break
    try:
        home_str = str(Path.home())
    except RuntimeError:
        return False
    return _valid_home(home_str)


def _expand_openclaw_path(value: str | Path, *, label: str = "path") -> Path:
    """Validate and expand an OpenClaw path without misdirecting ``~`` or trimming spaces."""
    raw = os.fsdecode(os.fspath(value))
    if _has_control_chars(raw):
        raise ValueError(f"{label} must not contain control characters")
    if not raw.strip():
        raise ValueError(f"{label} must not be empty")
    if raw.startswith("~"):
        if _is_current_user_tilde(raw) or (os.name != "nt" and not raw.startswith("~\\")):
            if not _has_available_home(raw):
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank")
            try:
                expanded = os.path.expanduser(raw)
            except RuntimeError as exc:
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank") from exc
            if expanded.startswith("~") or not _valid_home(expanded):
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank")
            return Path(expanded)
    resolved = Path(raw)
    if not resolved.is_absolute() and resolved.parts and resolved.parts[0].startswith("~"):
        return Path.cwd() / resolved
    return resolved


def _validate_config_target(path: Path, raw: str | Path | None = None) -> None:
    """Reject directory targets, broken symlinks, non-regular files, and bad ancestors."""
    seps = _platform_separators()
    raw_text = os.fsdecode(os.fspath(raw)) if raw is not None else str(path)
    if (
        raw_text.endswith(seps)
        or _is_bare_home_target(raw_text)
        or raw_text in (".", "..")
        or any(raw_text.endswith((f"{s}.", f"{s}..")) for s in seps)
    ):
        raise ValueError(f"openclaw config path is a directory: {raw_text}")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        for ancestor in path.parents:
            try:
                anc_st = os.lstat(ancestor)
            except FileNotFoundError:
                continue
            except NotADirectoryError as exc:
                raise ValueError(f"openclaw config path has a non-directory ancestor: {ancestor}") from exc
            except OSError as exc:
                raise ValueError(f"openclaw config path is invalid: {path}: {exc}") from exc
            if stat.S_ISLNK(anc_st.st_mode):
                try:
                    anc_st = os.stat(ancestor)
                except FileNotFoundError:
                    raise ValueError(
                        f"openclaw config path has a non-directory ancestor: {ancestor}"
                    ) from None
                except OSError as exc:
                    raise ValueError(f"openclaw config path is invalid: {path}: {exc}") from exc
            if not stat.S_ISDIR(anc_st.st_mode):
                raise ValueError(f"openclaw config path has a non-directory ancestor: {ancestor}") from None
            break
        return
    except NotADirectoryError as exc:
        raise ValueError(f"openclaw config path has a non-directory ancestor: {path}") from exc
    except OSError as exc:
        raise ValueError(f"openclaw config path is invalid: {path}: {exc}") from exc
    target_st = st
    if stat.S_ISLNK(st.st_mode):
        try:
            target_st = os.stat(path)
        except FileNotFoundError as exc:
            raise ValueError(f"openclaw config path is a broken symlink: {path}") from exc
        except OSError as exc:
            raise ValueError(f"openclaw config path is invalid: {path}: {exc}") from exc
    if stat.S_ISDIR(target_st.st_mode):
        raise ValueError(f"openclaw config path is a directory: {path}")
    if not stat.S_ISREG(target_st.st_mode):
        raise ValueError(f"openclaw config path must be a regular file: {path}")


_DEFAULT_OPENCLAW_DIR: Path | None = (Path.home() / ".openclaw") if _has_available_home() else None
_OPENCLAW_DIR: str | Path | None = _DEFAULT_OPENCLAW_DIR
_DEFAULT_MCPORTER_DIR: Path | None = (
    (_DEFAULT_OPENCLAW_DIR / "mcporter") if _DEFAULT_OPENCLAW_DIR is not None else None
)
_MCPORTER_DIR: str | Path | None = _DEFAULT_MCPORTER_DIR


def _normalize_path_arg(value: str | Path | None, *, label: str = "path") -> Path | None:
    """Return a validated, expanded Path for *value*, or None when unset/blank."""
    if value is None:
        return None
    raw = os.fsdecode(os.fspath(value))
    if _has_control_chars(raw):
        raise ValueError(f"{label} must not contain control characters")
    return _expand_openclaw_path(raw, label=label) if raw.strip() else None


def _is_safe_task_id(task_id: object) -> bool:
    """Return True when *task_id* is a single-segment, non-traversing task ID."""
    from ._common import validate_task_id

    try:
        validate_task_id(task_id)
    except ValueError:
        return False
    return True


def _safe_unlink_file(target: Path, expected_parent: Path) -> None:
    """Unlink a regular file or symlink (including broken symlinks) inside *expected_parent*."""
    if expected_parent.is_symlink() or not expected_parent.is_dir():
        return
    try:
        if target.parent.resolve() != expected_parent.resolve():
            return
    except (OSError, RuntimeError):
        return
    try:
        if target.is_symlink():
            target.unlink(missing_ok=True)
            return
        if not target.exists() or target.is_dir():
            return
        target.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Failed to remove leftover artifact %s: %s", target, exc)
        return


def resolve_openclaw_dir(
    config_path: str | Path | None = None,
    openclaw_dir: str | Path | None = None,
) -> Path:
    """Resolve the OpenClaw state directory for skill/mcporter cleanup.

    Precedence:
    1. Explicit *openclaw_dir* argument
    2. Parent directory of explicit *config_path* argument
    3. Overridden module-level ``_OPENCLAW_DIR``
    4. Parent directory of ``OPENCLAW_CONFIG`` environment variable
    5. Fallback to ``Path.home() / ".openclaw"``
    """
    explicit_dir = _normalize_path_arg(openclaw_dir, label="openclaw_dir")
    if explicit_dir is not None:
        return explicit_dir
    explicit_cfg = _normalize_path_arg(config_path, label="config_path")
    if explicit_cfg is not None:
        _validate_config_target(explicit_cfg, raw=config_path)
        return explicit_cfg.parent
    if _OPENCLAW_DIR != _DEFAULT_OPENCLAW_DIR:
        patched = _normalize_path_arg(_OPENCLAW_DIR, label="_OPENCLAW_DIR")
        if patched is not None:
            return patched
    raw_env_config = os.environ.get("OPENCLAW_CONFIG")
    env_config = _normalize_path_arg(raw_env_config, label="OPENCLAW_CONFIG")
    if env_config is not None:
        _validate_config_target(env_config, raw=raw_env_config)
        return env_config.parent
    if not _has_available_home():
        raise ValueError("Cannot resolve default openclaw directory: home directory is unavailable or blank")
    return _expand_openclaw_path("~", label="home directory") / ".openclaw"


def generate_task_skill(task_yaml: str, task_id: str, port_offset: int = 0) -> None:
    """No-op: MCP tools are now exposed via gateway bridge, not mcporter."""
    pass


def cleanup_task_skill(
    task_id: str,
    *,
    config_path: str | Path | None = None,
    openclaw_dir: str | Path | None = None,
) -> None:
    """Remove any leftover TOOLS.md and mcporter config from previous runs."""
    from ._common import task_agent_id, validate_task_id

    if not _is_safe_task_id(task_id):
        return
    safe_task_id = validate_task_id(task_id)
    agent_id = task_agent_id(safe_task_id)
    explicit_dir = _normalize_path_arg(openclaw_dir, label="openclaw_dir")
    explicit_cfg = _normalize_path_arg(config_path, label="config_path")
    state_dir = resolve_openclaw_dir(
        config_path=config_path,
        openclaw_dir=openclaw_dir,
    )
    if explicit_dir is None and explicit_cfg is None and _MCPORTER_DIR != _DEFAULT_MCPORTER_DIR:
        patched_mcporter = _normalize_path_arg(_MCPORTER_DIR, label="_MCPORTER_DIR")
        mcporter_dir = patched_mcporter if patched_mcporter is not None else state_dir / "mcporter"
    else:
        mcporter_dir = state_dir / "mcporter"

    mcporter = mcporter_dir / f"claw-eval-{safe_task_id.lower()}.json"
    _safe_unlink_file(mcporter, mcporter_dir)

    workspace = state_dir / f"workspace-{agent_id.lower()}"
    tools_md = workspace / "TOOLS.md"
    _safe_unlink_file(tools_md, workspace)
