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
from pathlib import Path
from typing import Any

from swe_runner.common.dataset_registry import expand_home_path

# ---------------------------------------------------------------------------
# Raw config loading
# ---------------------------------------------------------------------------


def _has_control_char(value: str) -> bool:
    """Return True when *value* contains a Unicode control character (category Cc)."""
    return any(unicodedata.category(ch) == "Cc" for ch in value)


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


def _expand_openclaw_path(raw: str, label: str) -> Path:
    """Expand a leading '~' only when home is available and keep './~/...' under cwd."""
    try:
        expanded = expand_home_path(raw)
    except ValueError as exc:
        raise RuntimeError(f"Invalid {label}: {exc}") from exc
    _validate_path_text(str(expanded), label)
    return expanded


def resolve_openclaw_state_dir_from_env() -> Path | None:
    """Return the OpenClaw state dir selected by env vars, or None for the default."""
    for env_name in ("OPENCLAW_STATE_DIR", "OPENCLAW_HOME"):
        original = os.getenv(env_name) or ""
        if not original.strip():
            continue
        _validate_path_text(original, env_name)
        return _expand_openclaw_path(original, env_name)
    return None


def resolve_openclaw_state_dir() -> Path:
    """Resolve the OpenClaw state dir: OPENCLAW_STATE_DIR, OPENCLAW_HOME, or ~/.openclaw."""
    override = resolve_openclaw_state_dir_from_env()
    if override is not None:
        return override
    return resolve_openclaw_home_dir() / ".openclaw"


def resolve_openclaw_config_path_from_env() -> Path | None:
    """Return the OpenClaw config path selected by OPENCLAW_CONFIG_PATH, or None."""
    original = os.getenv("OPENCLAW_CONFIG_PATH") or ""
    if not original.strip():
        return None
    _validate_path_text(original, "OPENCLAW_CONFIG_PATH")
    return _expand_openclaw_path(original, "OPENCLAW_CONFIG_PATH")


def resolve_openclaw_config_path(config_path: Path | str | None = None) -> Path:
    """Resolve the host OpenClaw config used as the per-case profile template."""
    if config_path is not None:
        raw_path = os.fspath(config_path)
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise RuntimeError("Invalid OpenClaw config path: path must be non-empty and free of control characters")
        _validate_path_text(raw_path, "OpenClaw config path")
        return _expand_openclaw_path(raw_path, "OpenClaw config path")
    env_config_path = resolve_openclaw_config_path_from_env()
    if env_config_path is not None:
        return env_config_path
    return resolve_openclaw_state_dir() / "openclaw.json"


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
        data = json5.loads(raw_text)
    except (ValueError, RecursionError) as exc:
        raise RuntimeError(f"Invalid OpenClaw config in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Invalid OpenClaw config: root value must be an object")
    return data
