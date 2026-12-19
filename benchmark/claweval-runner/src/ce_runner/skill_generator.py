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

import os
from pathlib import Path

from ._common import task_agent_id

_DEFAULT_OPENCLAW_DIR = Path.home() / ".openclaw"
_OPENCLAW_DIR = _DEFAULT_OPENCLAW_DIR
_MCPORTER_DIR = _OPENCLAW_DIR / "mcporter"


def _normalize_path_arg(value: str | Path | None) -> Path | None:
    """Return an expanded Path for *value*, or None when unset/blank."""
    if value is None:
        return None
    raw = os.fspath(value)
    if not str(raw).strip():
        return None
    return Path(raw).expanduser()


def _is_safe_task_id(task_id: object) -> bool:
    """Return True when *task_id* is a single-segment, non-traversing task ID."""
    if not isinstance(task_id, str):
        return False
    if (
        not task_id.strip()
        or task_id in {".", ".."}
        or "/" in task_id
        or "\\" in task_id
        or "\x00" in task_id
        or ".." in task_id
    ):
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
    if target.is_symlink():
        target.unlink(missing_ok=True)
        return
    if not target.exists() or target.is_dir():
        return
    target.unlink(missing_ok=True)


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
    explicit_dir = _normalize_path_arg(openclaw_dir)
    if explicit_dir is not None:
        return explicit_dir
    explicit_cfg = _normalize_path_arg(config_path)
    if explicit_cfg is not None:
        return explicit_cfg.parent
    if _OPENCLAW_DIR != _DEFAULT_OPENCLAW_DIR:
        patched = _normalize_path_arg(_OPENCLAW_DIR)
        if patched is not None:
            return patched
    env_config = _normalize_path_arg(os.environ.get("OPENCLAW_CONFIG"))
    if env_config is not None:
        return env_config.parent
    return Path.home() / ".openclaw"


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
    if not _is_safe_task_id(task_id):
        return
    agent_id = task_agent_id(task_id)
    explicit_dir = _normalize_path_arg(openclaw_dir)
    explicit_cfg = _normalize_path_arg(config_path)
    state_dir = resolve_openclaw_dir(
        config_path=explicit_cfg,
        openclaw_dir=explicit_dir,
    )
    mcporter_dir = (
        Path(_MCPORTER_DIR).expanduser()
        if (
            explicit_dir is None
            and explicit_cfg is None
            and _MCPORTER_DIR != _DEFAULT_OPENCLAW_DIR / "mcporter"
        )
        else state_dir / "mcporter"
    )

    mcporter = mcporter_dir / f"claw-eval-{task_id.lower()}.json"
    _safe_unlink_file(mcporter, mcporter_dir)

    workspace = state_dir / f"workspace-{agent_id.lower()}"
    tools_md = workspace / "TOOLS.md"
    _safe_unlink_file(tools_md, workspace)
