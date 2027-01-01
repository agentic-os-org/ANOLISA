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

from __future__ import annotations

import os
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from swe_runner.common.dataset_json import unique_fields
from swe_runner.common.dataset_registry import expand_home_path
from swe_runner.common.path_validation import (
    _is_directory_syntax,
    resolve_directory_path,
    resolve_file_path,
    resolve_filesystem_path,
)

_OPENCLAW_PROFILE_ENV_VARS = (
    "OPENCLAW_CONFIG_PATH",
    "OPENCLAW_STATE_DIR",
    "OPENCLAW_HOME",
    "OPENCLAW_CONFIG",
)

# ---------------------------------------------------------------------------
# Raw config loading
# ---------------------------------------------------------------------------


def _has_control_char(value: str) -> bool:
    """Return True when *value* contains a Unicode control character (category Cc)."""
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _has_non_whitespace_control_char(value: str) -> bool:
    """Return True for Unicode Cc characters outside ASCII blank-env whitespace."""
    return any(ch not in " \t\r\n" and unicodedata.category(ch) == "Cc" for ch in value)


def _validate_path_text(raw: str, label: str) -> str:
    """Reject control characters in a path selected from env or arguments."""
    if _has_control_char(raw):
        raise RuntimeError(f"Invalid {label}: path must not contain control characters")
    return raw


def resolve_openclaw_home_dir() -> Path:
    """Resolve the current user's home directory without falling back to '/'."""
    try:
        home = expand_home_path("~")
    except ValueError as exc:
        raise RuntimeError(f"Cannot resolve OpenClaw home directory: {exc}") from exc
    _validate_path_text(str(home), "OpenClaw home directory")
    return home


def _resolve_openclaw_dir(raw: str | Path, label: str) -> Path:
    """Validate and expand a directory path while preserving RuntimeError contracts."""
    try:
        resolved = resolve_directory_path(raw, label=label)
    except ValueError as exc:
        raise RuntimeError(f"Invalid {label}: {exc}") from exc
    _validate_path_text(str(resolved), label)
    return resolved


def _resolve_openclaw_config_target(raw: str | Path, label: str) -> Path:
    """Validate an OpenClaw config path against syntax, broken-symlink, and ancestor errors."""
    raw_text = os.fspath(raw)
    if not isinstance(raw_text, str):
        raise RuntimeError(f"Invalid {label}: path must be non-empty and free of control characters")
    _validate_path_text(raw_text, label)
    if not raw_text.strip():
        raise RuntimeError(f"Invalid {label}: path must be non-empty and free of control characters")
    if _is_directory_syntax(raw_text):
        raise RuntimeError(f"Invalid {label}: must be a file path, not a directory path: {raw_text!r}")
    try:
        resolved = resolve_filesystem_path(raw_text, label=label)
    except ValueError as exc:
        raise RuntimeError(f"Invalid {label}: {exc}") from exc
    except OSError as exc:
        if getattr(exc, "winerror", None) == 123:
            resolved = expand_home_path(raw_text)
        else:
            raise RuntimeError(f"Invalid {label}: {exc}") from exc
    _validate_path_text(str(resolved), label)
    return resolved


def resolve_openclaw_state_dir_from_env() -> Path | None:
    """Return the OpenClaw state dir selected by env vars, or None for the default."""
    for env_name in ("OPENCLAW_STATE_DIR", "OPENCLAW_HOME"):
        original = os.getenv(env_name) or ""
        if _has_non_whitespace_control_char(original):
            _validate_path_text(original, env_name)
        if not original.strip():
            continue
        _validate_path_text(original, env_name)
        return _resolve_openclaw_dir(original, env_name)
    return None


def resolve_openclaw_state_dir() -> Path:
    """Resolve the OpenClaw state dir: OPENCLAW_STATE_DIR, OPENCLAW_HOME, or ~/.openclaw."""
    override = resolve_openclaw_state_dir_from_env()
    if override is not None:
        return override
    return _resolve_openclaw_dir(resolve_openclaw_home_dir() / ".openclaw", "OpenClaw state directory")


def resolve_openclaw_config_path_from_env() -> Path | None:
    """Return the OpenClaw config path selected by OPENCLAW_CONFIG_PATH, or None."""
    original = os.getenv("OPENCLAW_CONFIG_PATH") or ""
    if _has_non_whitespace_control_char(original):
        _validate_path_text(original, "OPENCLAW_CONFIG_PATH")
    if not original.strip():
        return None
    _validate_path_text(original, "OPENCLAW_CONFIG_PATH")
    return _resolve_openclaw_config_target(original, "OPENCLAW_CONFIG_PATH")


def resolve_openclaw_config_path(config_path: Path | str | None = None) -> Path:
    """Resolve the host OpenClaw config used as the per-case profile template."""
    if config_path is not None:
        return _resolve_openclaw_config_target(config_path, "OpenClaw config path")
    env_config_path = resolve_openclaw_config_path_from_env()
    if env_config_path is not None:
        return env_config_path
    return _resolve_openclaw_config_target(resolve_openclaw_state_dir() / "openclaw.json", "OpenClaw config path")


def build_openclaw_profile_env(
    config_path: Path | str | None = None,
    state_dir: Path | str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a child process environment pinned to one per-case OpenClaw profile.

    Copies ``base_env`` (or ``os.environ``), removes inherited OpenClaw path
    overrides (``OPENCLAW_CONFIG_PATH``, ``OPENCLAW_STATE_DIR``,
    ``OPENCLAW_HOME``, ``OPENCLAW_CONFIG``), and when ``config_path`` or
    ``state_dir`` is provided pins ``OPENCLAW_CONFIG_PATH`` and
    ``OPENCLAW_STATE_DIR`` to absolute paths (defaulting ``OPENCLAW_STATE_DIR``
    to ``resolved_config.parent``).
    """
    env = dict(os.environ if base_env is None else base_env)
    for env_name in _OPENCLAW_PROFILE_ENV_VARS:
        env.pop(env_name, None)

    resolved_config: Path | None = None
    if config_path is not None:
        resolved_config = Path(os.path.abspath(resolve_file_path(config_path, label="config_path")))
        env["OPENCLAW_CONFIG_PATH"] = str(resolved_config)

    resolved_state_dir: Path | None = None
    if state_dir is not None:
        resolved_state_dir = Path(os.path.abspath(resolve_directory_path(state_dir, label="state_dir")))
    elif resolved_config is not None:
        resolved_state_dir = resolved_config.parent

    if resolved_state_dir is not None:
        env["OPENCLAW_STATE_DIR"] = str(resolved_state_dir)

    return env


def load_openclaw_config(config_path: Path | None = None) -> dict[str, Any]:
    path = resolve_openclaw_config_path(config_path)
    try:
        is_symlink = path.is_symlink()
        exists = path.exists()
    except OSError as exc:
        raise RuntimeError(f"Failed to read OpenClaw config in {path}: {exc}") from exc

    if not exists:
        if is_symlink:
            raise RuntimeError(f"Invalid OpenClaw config in {path}: broken symlink")
        return {}

    try:
        if not path.is_dir() and not path.is_file():
            raise RuntimeError(f"Failed to read OpenClaw config in {path}: not a regular file")
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"Failed to read OpenClaw config in {path}: {exc}") from exc
    import json5

    try:
        data = json5.loads(
            raw_text,
            allow_duplicate_keys=False,
            object_pairs_hook=lambda pairs: unique_fields(pairs, str(path)),
        )
    except (ValueError, RecursionError) as exc:
        raise RuntimeError(f"Invalid OpenClaw config in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Invalid OpenClaw config: root value must be an object")
    return data
