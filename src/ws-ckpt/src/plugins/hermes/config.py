"""Configuration for the ws-ckpt Hermes plugin."""

import os
import sys
from dataclasses import dataclass, field
from typing import Any, List, Set

# Message truncation length, hardcoded at 80 characters.
MSG_TRUNCATE_LEN = 80


def emit_diagnostic(message: str) -> None:
    """Print a hook diagnostic even when stdout cannot encode the text."""
    try:
        print(message, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        safe = message.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(safe, flush=True)


@dataclass
class HermesPluginConfig:
    workspace: str  # Workspace directory path
    auto_checkpoint: bool  # Whether to auto-checkpoint on each turn
    cron_schedules: List[str] = field(default_factory=list)


def _read_yaml_config() -> dict:
    """Read plugin config from ~/.hermes/config.yaml safely.

    Returns the 'plugins.ws-ckpt' section as a dict, or empty dict on failure.
    """
    try:
        from hermes_cli.config import cfg_get, load_config as hermes_load_config

        config = hermes_load_config()
        section = cfg_get(config, "plugins", "ws-ckpt", default={})
        # `or {}` only covers falsy values. A hand-edited or script-written
        # `plugins:\n  ws-ckpt: just-a-scalar` is truthy, reaches `load_config`,
        # and `yaml_cfg.get(...)` then raises AttributeError during plugin
        # import, taking down every ws-ckpt tool and hook rather than one field.
        return section if isinstance(section, dict) else {}
    except Exception:
        # hermes_cli not available (e.g. standalone testing) or config missing
        return {}


def _has_control_chars(value: str) -> bool:
    """Return True if value contains NUL or any ASCII control character."""
    return "\x00" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _parse_workspace(raw: Any) -> str:
    """Return a stripped workspace path from YAML, preserving control chars for rejection."""
    if isinstance(raw, str):
        return raw if _has_control_chars(raw) else raw.strip()
    if isinstance(raw, os.PathLike):
        path = os.fspath(raw)
        if not isinstance(path, str):
            return ""
        return path if _has_control_chars(path) else path.strip()
    return ""


def _parse_auto_checkpoint(raw: Any) -> bool:
    """Parse an autoCheckpoint value without coercing composite containers."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (str, int)):
        return str(raw).strip().lower() in ("true", "1", "yes", "on")
    return False


def load_config() -> HermesPluginConfig:
    """Load plugin config. Priority: env vars > config.yaml > defaults.

    Config in ~/.hermes/config.yaml (camelCase keys, matching OpenClaw):
        plugins:
          ws-ckpt:
            autoCheckpoint: true
            workspace: /path/to/project

    Environment variable overrides:
        WS_CKPT_AUTO_CHECKPOINT=true
        WS_CKPT_WORKSPACE=/path/to/project
    """
    yaml_cfg = _read_yaml_config()

    # workspace: env > yaml > empty (no fallback — caller must handle absence)
    env_ws_raw = os.environ.get("WS_CKPT_WORKSPACE", "")
    if isinstance(env_ws_raw, str) and _has_control_chars(env_ws_raw):
        emit_diagnostic(
            "[ws-ckpt] Ignoring invalid workspace configuration containing NUL or control characters"
        )
        workspace = ""
    else:
        env_ws = env_ws_raw.strip() if isinstance(env_ws_raw, str) else ""
        yaml_ws = _parse_workspace(yaml_cfg.get("workspace"))
        workspace = env_ws or yaml_ws
        if _has_control_chars(workspace):
            emit_diagnostic(
                "[ws-ckpt] Ignoring invalid workspace configuration containing NUL or control characters"
            )
            workspace = ""

    # autoCheckpoint: env > yaml > False
    env_auto = os.environ.get("WS_CKPT_AUTO_CHECKPOINT", "").strip()
    raw_auto = env_auto or yaml_cfg.get("autoCheckpoint", False)
    auto_checkpoint = _parse_auto_checkpoint(raw_auto)

    # cronSchedules: yaml only (no env override)
    from .cron import _trim_cron_padding, validate_cron_expr
    raw_cron = yaml_cfg.get("cronSchedules")
    cron_schedules: List[str] = []
    if isinstance(raw_cron, list):
        valid: List[str] = []
        seen: Set[str] = set()
        skipped: List[Any] = []
        for entry in raw_cron:
            if isinstance(entry, str):
                trimmed = _trim_cron_padding(entry)
                if not trimmed:
                    continue
                if validate_cron_expr(trimmed):
                    if trimmed not in seen:
                        seen.add(trimmed)
                        valid.append(trimmed)
                else:
                    skipped.append(entry)
            elif entry is not None:
                skipped.append(entry)
        if skipped:
            emit_diagnostic(f"[ws-ckpt] Ignoring invalid cron expression(s): {skipped}")
            if not valid:
                emit_diagnostic(
                    "[ws-ckpt] No valid cronSchedules remain; previously installed cron jobs may still be active. "
                    "Verify the workspace and run cronSchedules set [] to clear them."
                )
        cron_schedules = valid
    elif raw_cron is not None:
        emit_diagnostic(
            f"[ws-ckpt] Ignoring non-list cronSchedules configuration: {type(raw_cron).__name__}"
        )
        emit_diagnostic(
            "[ws-ckpt] No valid cronSchedules remain; previously installed cron jobs may still be active. "
            "Verify the workspace and run cronSchedules set [] to clear them."
        )

    return HermesPluginConfig(
        workspace=workspace,
        auto_checkpoint=auto_checkpoint,
        cron_schedules=cron_schedules,
    )
