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

"""Configure openclaw settings.
   
Sets:
  1. contextWindow = 256000 on all model definitions
  2. reserveTokensFloor = 40000 under agents.defaults.compaction (env: CE_RESERVE_TOKENS)
  3. heartbeat disabled (every = "0m")
  4. temperature = 0 under agents.defaults.params
  5. "image" added to model input arrays (idempotent — safe to call multiple times)
  6. gateway.http.endpoints.chatCompletions.enabled = true
  7. images.allowUrl = true with standard allowedMimes
  8. agents.defaults.skipBootstrap = true
  9. gateway.port = 18789 (if not configured)
"""

import argparse
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

def _safe_home() -> Path:
    try:
        return Path.home()
    except RuntimeError:
        home_env = os.environ.get("HOME", "").strip()
        return Path(home_env) if home_env else Path.cwd()


def _expand_path(path: str | Path) -> Path:
    raw = os.fspath(path)
    try:
        return Path(raw).expanduser()
    except RuntimeError:
        home_env = os.environ.get("HOME", "").strip()
        if home_env and (raw == "~" or raw.startswith(("~/", "~\\"))):
            suffix = raw[2:] if len(raw) > 1 else ""
            return Path(home_env) / suffix if suffix else Path(home_env)
        return Path(raw)


_DEFAULT_OPENCLAW_CONFIG = _safe_home() / ".openclaw" / "openclaw.json"


def _initial_openclaw_config() -> Path:
    env_config = os.environ.get("OPENCLAW_CONFIG", "").strip()
    if env_config:
        return _expand_path(env_config)
    return _DEFAULT_OPENCLAW_CONFIG


_INITIAL_OPENCLAW_CONFIG = _initial_openclaw_config()
OPENCLAW_CONFIG = _INITIAL_OPENCLAW_CONFIG

_ALLOWED_IMAGE_MIMES = ["image/jpeg", "image/png", "image/gif", "image/webp"]


def resolve_openclaw_config_path(config_path: str | Path | None = None) -> Path:
    """Resolve openclaw.json path: explicit arg > patched global > env > default."""
    if config_path:
        return _expand_path(config_path)
    if OPENCLAW_CONFIG != _INITIAL_OPENCLAW_CONFIG:
        return _expand_path(OPENCLAW_CONFIG)
    env_config = os.environ.get("OPENCLAW_CONFIG", "").strip()
    if env_config:
        return _expand_path(env_config)
    return _safe_home() / ".openclaw" / "openclaw.json"


def write_config_atomically(config: dict, config_path: Path | str) -> None:
    """Publish a complete config without truncating the current file first."""
    expanded = _expand_path(config_path)
    target = expanded.resolve()
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except OSError:
        mode = 0o600
    fd, temporary_path = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as temporary_file:
            json.dump(config, temporary_file, indent=2, ensure_ascii=False)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.chmod(temporary_path, mode)
        os.replace(temporary_path, target)
    except BaseException:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass
        raise


def _parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Configure openclaw settings for claw-eval + ce-runner",
    )
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Path to openclaw.json (default: $OPENCLAW_CONFIG or ~/.openclaw/openclaw.json)",
    )
    if argv is None:
        if sys.argv and Path(sys.argv[0]).name == Path(__file__).name:
            argv = sys.argv[1:]
        else:
            argv = []
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_cli_args(argv)
    config_path = resolve_openclaw_config_path(args.config)
    with open(config_path, encoding="utf-8") as f:
        config = json.load(f)

    changes: list[str] = []

    # 1. Set contextWindow = 256000 on all model definitions
    providers = config.setdefault("models", {}).setdefault("providers", {})
    for provider_name, provider in providers.items():
        models = provider.get("models", [])
        for model_entry in models:
            old_cw = model_entry.get("contextWindow")
            model_entry["contextWindow"] = 256000
            model_id = model_entry.get("id", "?")
            changes.append(
                f"  models.providers.{provider_name}.models[{model_id}].contextWindow: "
                f"{old_cw} -> 256000"
            )

    # 2. Set reserveTokensFloor = 256000 under agents.defaults.compaction
    defaults = config.setdefault("agents", {}).setdefault("defaults", {})
    compaction = defaults.setdefault("compaction", {})
    reserve_tokens = int(os.environ.get("CE_RESERVE_TOKENS", "40000"))
    old_rtf = compaction.get("reserveTokensFloor", "not set")
    compaction["reserveTokensFloor"] = reserve_tokens
    changes.append(
        f"  agents.defaults.compaction.reserveTokensFloor: {old_rtf} -> {reserve_tokens}"
    )

    # 3. Disable heartbeat
    old_hb = defaults.get("heartbeat", {}).get("every", "not set") if "heartbeat" in defaults else "not set"
    defaults["heartbeat"] = {"every": "0m"}
    changes.append(f"  agents.defaults.heartbeat.every: {old_hb} -> '0m'")

    # 4. Set temperature = 0
    params = defaults.setdefault("params", {})
    old_temp = params.get("temperature", "not set")
    params["temperature"] = 0
    changes.append(f"  agents.defaults.params.temperature: {old_temp} -> 0")

    # 5. Add "image" to model input arrays (idempotent)
    for provider_name, provider in providers.items():
        models = provider.get("models", [])
        for model_entry in models:
            model_input = model_entry.setdefault("input", ["text"])
            if "image" not in model_input:
                model_input.append("image")
                model_id = model_entry.get("id", "?")
                changes.append(
                    f"  models.providers.{provider_name}.models[{model_id}].input: "
                    f"added 'image'"
                )

    # 6. Enable chatCompletions endpoint
    gateway = config.setdefault("gateway", {})
    http = gateway.setdefault("http", {})
    endpoints = http.setdefault("endpoints", {})
    cc = endpoints.setdefault("chatCompletions", {})
    old_cc = cc.get("enabled", "not set")
    cc["enabled"] = True
    changes.append(f"  gateway.http.endpoints.chatCompletions.enabled: {old_cc} -> true")

    # 7. Enable images.allowUrl with allowedMimes
    cc_images = cc.setdefault("images", {})
    old_allow = cc_images.get("allowUrl", "not set")
    cc_images["allowUrl"] = True
    old_mimes = cc_images.get("allowedMimes", "not set")
    cc_images["allowedMimes"] = _ALLOWED_IMAGE_MIMES
    changes.append(f"  gateway.http.endpoints.chatCompletions.images.allowUrl: {old_allow} -> true")
    changes.append(f"  gateway.http.endpoints.chatCompletions.images.allowedMimes: "
                   f"{old_mimes} -> {_ALLOWED_IMAGE_MIMES}")

    # 8. Set agents.defaults.skipBootstrap = true
    old_sb = defaults.get("skipBootstrap", "not set")
    defaults["skipBootstrap"] = True
    changes.append(f"  agents.defaults.skipBootstrap: {old_sb} -> true")

    # 9. Enable /mcp and /plugins commands
    commands = config.setdefault("commands", {})
    old_mcp = commands.get("mcp", "not set")
    commands["mcp"] = True
    changes.append(f"  commands.mcp: {old_mcp} -> true")
    old_plugins = commands.get("plugins", "not set")
    commands["plugins"] = True
    changes.append(f"  commands.plugins: {old_plugins} -> true")

    # 10. Configure gateway port if not set
    gateway = config.setdefault("gateway", {})
    old_port = gateway.get("port", "not set")
    if old_port == "not set":
        gateway["port"] = 18789
        changes.append(f"  gateway.port: {old_port} -> 18789")
    else:
        changes.append(f"  gateway.port: {old_port} (already configured)")

    # Publish only after the full serialization succeeds; OpenClaw may read
    # this file while the gateway is running.
    write_config_atomically(config, config_path)

    print(f"Updated {config_path}:")
    for c in changes:
        print(c)


if __name__ == "__main__":
    main(sys.argv[1:])
