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
        return Path(config_path).expanduser()
    env_config_path = (os.getenv("OPENCLAW_CONFIG_PATH") or "").strip()
    if env_config_path:
        return Path(env_config_path).expanduser()
    return Path.home() / ".openclaw" / "openclaw.json"


def load_openclaw_config(config_path: Path | None = None) -> dict[str, Any]:
    path = resolve_openclaw_config_path(config_path)
    if not path.exists():
        return {}
    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"Failed to read OpenClaw config in {path}: {exc}") from exc
    try:
        data = json5.loads(raw_text)
    except ValueError as exc:
        raise RuntimeError(f"Invalid OpenClaw config in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Invalid OpenClaw config: root value must be an object")
    return data
