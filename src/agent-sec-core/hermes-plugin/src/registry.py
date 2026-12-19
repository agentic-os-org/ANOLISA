"""Capability registry — config loading, safe wrapping, and registration."""

from __future__ import annotations

import logging
import os
import time
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .hook_config import (  # noqa: TID252 - standalone plugin package
    env_flag_enabled,
    parse_bool_config,
)

if TYPE_CHECKING:
    from .capabilities.base import AgentSecCoreCapability

logger = logging.getLogger("agent-sec-core")

_CAPABILITY_ENABLED_ENV = {
    "code-scan": "CODE_SCANNER_HOOK_ENABLED",
    "observability": "OBSERVABILITY_HOOK_ENABLED",
    "pii-scan-user-input": "PII_CHECKER_HOOK_ENABLED",
    "prompt-scan-user-input": "PROMPT_SCANNER_HOOK_ENABLED",
    "skill-ledger": "SKILL_LEDGER_HOOK_ENABLED",
}

# If a single hook invocation exceeds this threshold (seconds), emit a warning.
_SLOW_HOOK_THRESHOLD = 2.0


def load_config(plugin_dir: Path) -> dict[str, Any]:
    """Load config.toml from the plugin directory.

    Returns an empty dict on any failure (fail-open).
    """
    config_path = plugin_dir / "config.toml"
    try:
        with open(config_path, "rb") as f:
            return tomllib.load(f)
    except (FileNotFoundError, tomllib.TOMLDecodeError, OSError) as e:
        logger.warning(f"[agent-sec-core] Failed to load config: {e}")
        return {}


def safe_hook_wrapper(callback, capability_id: str):
    """Wrap a hook callback with try/except and performance logging.

    - Catches all exceptions → logs and returns None (fail-open)
    - Logs a warning when execution exceeds _SLOW_HOOK_THRESHOLD
    """

    def wrapper(*args, **kwargs):
        start = time.monotonic()
        try:
            result = callback(*args, **kwargs)
        except Exception as e:
            logger.error(f"[agent-sec-core] {capability_id} hook error: {e}")
            return None
        elapsed = time.monotonic() - start
        if elapsed > _SLOW_HOOK_THRESHOLD:
            logger.warning(
                f"[agent-sec-core] {capability_id} slow hook: {elapsed:.2f}s"
            )
        return result

    return wrapper


def register_capabilities(
    ctx: Any, capabilities: list[AgentSecCoreCapability], config: Any
) -> None:
    """Register all enabled capabilities with the Hermes plugin context."""
    if not isinstance(config, dict) or "capabilities" not in config:
        logger.error(
            "[agent-sec-core] config missing [capabilities] section, no capabilities registered"
        )
        return
    caps_config = config["capabilities"]
    if not isinstance(caps_config, dict):
        logger.error(
            "[agent-sec-core] config [capabilities] section must be a table, no capabilities registered"
        )
        return

    for cap in capabilities:
        if cap.id not in caps_config:
            logger.error(
                f"[agent-sec-core] {cap.id} config section [capabilities.{cap.id}] not found, skipping"
            )
            continue
        cap_config = caps_config[cap.id]
        if not isinstance(cap_config, dict):
            logger.error(
                f"[agent-sec-core] {cap.id} config section [capabilities.{cap.id}] must be a table, skipping"
            )
            continue
        if "enabled" not in cap_config:
            logger.error(
                f"[agent-sec-core] {cap.id} config missing required key 'enabled', skipping"
            )
            continue
        raw_enabled_cfg = cap_config["enabled"]
        enabled = parse_bool_config(raw_enabled_cfg, False)
        if not isinstance(raw_enabled_cfg, bool) and not (
            isinstance(raw_enabled_cfg, str)
            and raw_enabled_cfg.strip().lower() in {"true", "false"}
        ):
            logger.warning(
                f"[agent-sec-core] {cap.id} config has invalid 'enabled'={raw_enabled_cfg!r}, treating as disabled"
            )
        enabled_env = _CAPABILITY_ENABLED_ENV.get(cap.id)
        if enabled_env is not None:
            raw_enabled = os.environ.get(enabled_env, "").strip().lower()
            if raw_enabled in {"true", "false"}:
                enabled = env_flag_enabled(enabled_env, enabled)
        if not enabled:
            logger.info(f"[agent-sec-core] {cap.id} disabled by config, skipping")
            continue
        try:
            cap.register(ctx, cap_config)
            logger.info(f"[agent-sec-core] {cap.id} registered successfully")
        except Exception as e:
            logger.error(f"[agent-sec-core] {cap.id} registration failed: {e}")
