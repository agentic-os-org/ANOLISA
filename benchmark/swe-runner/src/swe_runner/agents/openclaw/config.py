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
from pathlib import Path
from typing import Any

import json5

# ---------------------------------------------------------------------------
# Raw config loading
# ---------------------------------------------------------------------------


def resolve_openclaw_config_path(config_path: Path | None = None) -> Path:
    """Resolve the host OpenClaw config used as the per-case profile template."""
    if config_path is not None:
        raw_path = str(config_path)
        if not raw_path.strip() or "\x00" in raw_path:
            raise RuntimeError("Invalid OpenClaw config path: path must be non-empty and free of NUL bytes")
        return Path(config_path).expanduser()
    env_config_path = (os.getenv("OPENCLAW_CONFIG_PATH") or "").strip()
    if env_config_path:
        if "\x00" in env_config_path:
            raise RuntimeError("Invalid OPENCLAW_CONFIG_PATH: path must not contain NUL bytes")
        return Path(env_config_path).expanduser()
    return Path.home() / ".openclaw" / "openclaw.json"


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
    try:
        data = json5.loads(raw_text)
    except (ValueError, RecursionError) as exc:
        raise RuntimeError(f"Invalid OpenClaw config in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Invalid OpenClaw config: root value must be an object")
    return data
