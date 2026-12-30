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
  3. heartbeat disabled (every = "0m"; its other fields are kept)
  4. temperature = 0 under agents.defaults.params
  5. "image" added to model input arrays (idempotent — safe to call multiple times)
  6. gateway.http.endpoints.chatCompletions.enabled = true
  7. images.allowUrl = true with standard allowedMimes
  8. agents.defaults.skipBootstrap = true
  9. gateway.port = 18789 (if not configured)
"""

import argparse
from contextlib import suppress
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from io import BytesIO, TextIOWrapper
import json
import math
import os
import stat
import sys
import tempfile
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from config_paths import (  # noqa: E402
    expand_config_path as _expand_path,
    has_available_home as _has_available_home,
    has_control_chars as _has_control_chars,
    validate_file_target as _validate_file_target,
)


def _safe_home() -> Path:
    """Best-effort home path for import-time sentinel initialization only."""
    if _has_available_home("~"):
        try:
            return _expand_path("~")
        except ValueError:
            pass
    return Path.cwd()


OPENCLAW_CONFIG = _safe_home() / ".openclaw" / "openclaw.json"
_DEFAULT_OPENCLAW_CONFIG = OPENCLAW_CONFIG

_ALLOWED_IMAGE_MIMES = ["image/jpeg", "image/png", "image/gif", "image/webp"]
_DEFAULT_RESERVE_TOKENS = 40000
_DEFAULT_GATEWAY_PORT = 18789


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with suppress(OSError, ValueError):
                stream.reconfigure(errors="replace")


def resolve_config_path(config_path: str | Path | None = None) -> Path:
    """Resolve openclaw.json path: explicit arg > monkeypatched global > env > default."""
    if config_path is not None:
        resolved = _expand_path(config_path, label="--config")
        _validate_file_target(resolved, raw=config_path, label="--config")
        return resolved
    if OPENCLAW_CONFIG != _DEFAULT_OPENCLAW_CONFIG:
        resolved = _expand_path(OPENCLAW_CONFIG, label="OPENCLAW_CONFIG")
        _validate_file_target(resolved, raw=OPENCLAW_CONFIG, label="OPENCLAW_CONFIG")
        return resolved
    env_path = os.environ.get("OPENCLAW_CONFIG")
    if env_path is not None and (env_path.strip() or _has_control_chars(env_path)):
        resolved = _expand_path(env_path, label="OPENCLAW_CONFIG")
        _validate_file_target(resolved, raw=env_path, label="OPENCLAW_CONFIG")
        return resolved
    resolved = _expand_path("~", label="default config path") / ".openclaw" / "openclaw.json"
    _validate_file_target(resolved, label="default config path")
    return resolved


resolve_openclaw_config_path = resolve_config_path


def _ensure_dict(mapping: dict, key: str) -> dict:
    existing = mapping.get(key)
    if isinstance(existing, dict):
        return existing
    fresh: dict = {}
    mapping[key] = fresh
    return fresh


def _parse_reserve_tokens(raw: str | None) -> int:
    if raw is None:
        return _DEFAULT_RESERVE_TOKENS
    if _has_control_chars(raw):
        raise ValueError(
            f"CE_RESERVE_TOKENS must not contain control characters, got {raw!r}"
        )
    if not raw.strip():
        return _DEFAULT_RESERVE_TOKENS
    cleaned = raw.strip()
    if not cleaned.isascii() or "_" in cleaned:
        raise ValueError(f"CE_RESERVE_TOKENS must be a positive integer, got {raw!r}")
    try:
        value = int(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"CE_RESERVE_TOKENS must be a positive integer, got {raw!r}"
        ) from exc
    if value <= 0:
        raise ValueError(f"CE_RESERVE_TOKENS must be a positive integer, got {raw!r}")
    return value


def _is_valid_port(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 65535


def _normalize_model_input(model_entry: dict) -> bool:
    """Ensure ``model_entry['input']`` is a list containing ``'image'``."""
    existing = model_entry.get("input")
    if isinstance(existing, list):
        model_input = existing
    elif isinstance(existing, str) and existing.strip():
        model_input = [existing.strip()]
        model_entry["input"] = model_input
    else:
        model_input = ["text"]
        model_entry["input"] = model_input

    if "image" not in model_input:
        model_input.append("image")
        return True
    return False


def _reject_constant(_token: str) -> float:
    raise ValueError("it contains NaN or Infinity, which standard JSON does not allow")


def _parse_exact_float(token: str) -> float:
    """Parse a JSON number, refusing one that would change when written back."""
    value = float(token)
    try:
        # Compare values, not text: 1.10 and 1e2 may be reformatted safely.
        exact = math.isfinite(value) and Decimal(token) == Decimal(json.dumps(value))
    except InvalidOperation:
        exact = False
    if not exact:
        # Do not echo the token: errors may end up in shared setup logs.
        raise ValueError(
            "it contains a number that cannot be rewritten without changing its value"
        )
    return value


def _reject_repeated_keys(pairs: list[tuple[str, object]]) -> dict:
    """Refuse an object that would lose all but the last value of a key."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        # Do not name the key: errors may end up in shared logs.
        raise ValueError(
            "it contains an object with a repeated key, "
            "and rewriting it would keep only the last value"
        )
    return fields


@dataclass(frozen=True)
class _ConfigTarget:
    """Keep the selected path and the file that supplied the staged update."""

    path: Path
    resolved: Path
    previous: os.stat_result | None
    contents: bytes | None = field(default=None, repr=False)

    def unchanged(self) -> bool:
        try:
            current = self.path.stat()
        except FileNotFoundError:
            return (
                self.previous is None
                and not self.path.is_symlink()
                and self.path.resolve() == self.resolved
            )

        # Two hard links can name the same inode, but replace affects just one.
        if (
            self.previous is None
            or not os.path.samestat(self.previous, current)
            or self.path.resolve(strict=True) != self.resolved
            or self.previous.st_mode != current.st_mode
            or self.previous.st_size != current.st_size
            or self.previous.st_mtime_ns != current.st_mtime_ns
        ):
            return False
        if self.contents is None:
            # Direct writes need no read access to the existing file.
            return self.previous.st_ctime_ns == current.st_ctime_ns
        # An editor can preserve timestamps across a same-size edit.
        return self.resolved.read_bytes() == self.contents


def _load_config(config_path: Path) -> tuple[object, _ConfigTarget]:
    """Parse the exact bytes against which publication will be checked."""
    target = config_path.resolve(strict=True)
    with target.open("rb") as source:
        previous = os.fstat(source.fileno())
        contents = source.read()
    try:
        with TextIOWrapper(BytesIO(contents), encoding="utf-8-sig") as f:
            config = json.load(
                f,
                object_pairs_hook=_reject_repeated_keys,
                parse_float=_parse_exact_float,
                parse_constant=_reject_constant,
            )
    except RecursionError as exc:
        raise ValueError("it is nested too deeply to rewrite") from exc
    return config, _ConfigTarget(config_path, target, previous, contents)


def _write_target(config_path: Path | str | _ConfigTarget) -> _ConfigTarget:
    """Keep the read snapshot or capture metadata for a standalone write."""
    if isinstance(config_path, _ConfigTarget):
        return config_path
    expanded = _expand_path(config_path)
    _validate_file_target(expanded, raw=config_path, label="config path")
    target = expanded.resolve()
    try:
        previous = target.stat()
    except FileNotFoundError:
        previous = None
    return _ConfigTarget(expanded, target, previous)


def write_config_atomically(
    config: dict, config_path: Path | str | _ConfigTarget
) -> None:
    """Publish a complete config unless an intervening edit is detected."""
    source = _write_target(config_path)
    target = source.resolved
    if source.previous is None:
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = 0o600
    else:
        mode = stat.S_IMODE(source.previous.st_mode)
    fd, temporary_path = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as temporary_file:
            json.dump(
                config, temporary_file, indent=2, ensure_ascii=False, allow_nan=False
            )
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        with suppress(OSError):
            os.chmod(temporary_path, mode)
        if not source.unchanged():
            raise OSError("config changed during setup. Review the file and retry")
        os.replace(temporary_path, target)
    except BaseException:
        with suppress(OSError):
            os.unlink(temporary_path)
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
    _configure_stdio()
    args = _parse_cli_args(argv)
    try:
        config_path = resolve_config_path(args.config)
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    try:
        config, source = _load_config(config_path)
    except (OSError, ValueError) as exc:
        # ValueError also covers bad UTF-8, bad JSON and oversized integers.
        print(f"Error: failed to load {config_path}: {exc}", file=sys.stderr)
        sys.exit(1)

    if not isinstance(config, dict):
        print(
            f"Error: expected JSON object in {config_path}, got {type(config).__name__}",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        reserve_tokens = _parse_reserve_tokens(os.environ.get("CE_RESERVE_TOKENS"))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    changes: list[str] = []

    # 1. Set contextWindow = 256000 on all model definitions
    models_section = _ensure_dict(config, "models")
    providers = _ensure_dict(models_section, "providers")
    for provider_name, provider in providers.items():
        if not isinstance(provider, dict):
            continue
        models = provider.get("models")
        if not isinstance(models, list):
            continue
        for model_entry in models:
            if not isinstance(model_entry, dict):
                continue
            old_cw = model_entry.get("contextWindow")
            model_entry["contextWindow"] = 256000
            model_id = model_entry.get("id", "?")
            changes.append(
                f"  models.providers.{provider_name}.models[{model_id}].contextWindow: "
                f"{old_cw} -> 256000"
            )

    # 2. Set reserveTokensFloor under agents.defaults.compaction
    agents = _ensure_dict(config, "agents")
    defaults = _ensure_dict(agents, "defaults")
    compaction = _ensure_dict(defaults, "compaction")
    old_rtf = compaction.get("reserveTokensFloor", "not set")
    compaction["reserveTokensFloor"] = reserve_tokens
    changes.append(
        f"  agents.defaults.compaction.reserveTokensFloor: {old_rtf} -> {reserve_tokens}"
    )

    # 3. Disable heartbeat, but keep its other fields such as target and activeHours
    old_hb = defaults.get("heartbeat", "not set")
    if isinstance(old_hb, dict):
        old_hb = old_hb.get("every", "not set")
    _ensure_dict(defaults, "heartbeat")["every"] = "0m"
    changes.append(f"  agents.defaults.heartbeat.every: {old_hb} -> '0m'")

    # 4. Set temperature = 0
    params = _ensure_dict(defaults, "params")
    old_temp = params.get("temperature", "not set")
    params["temperature"] = 0
    changes.append(f"  agents.defaults.params.temperature: {old_temp} -> 0")

    # 5. Add "image" to model input arrays (idempotent)
    for provider_name, provider in providers.items():
        if not isinstance(provider, dict):
            continue
        models = provider.get("models")
        if not isinstance(models, list):
            continue
        for model_entry in models:
            if not isinstance(model_entry, dict):
                continue
            if _normalize_model_input(model_entry):
                model_id = model_entry.get("id", "?")
                changes.append(
                    f"  models.providers.{provider_name}.models[{model_id}].input: "
                    f"added 'image'"
                )

    # 6. Enable chatCompletions endpoint
    gateway = _ensure_dict(config, "gateway")
    http = _ensure_dict(gateway, "http")
    endpoints = _ensure_dict(http, "endpoints")
    cc = _ensure_dict(endpoints, "chatCompletions")
    old_cc = cc.get("enabled", "not set")
    cc["enabled"] = True
    changes.append(f"  gateway.http.endpoints.chatCompletions.enabled: {old_cc} -> true")

    # 7. Enable images.allowUrl with allowedMimes
    cc_images = _ensure_dict(cc, "images")
    old_allow = cc_images.get("allowUrl", "not set")
    cc_images["allowUrl"] = True
    old_mimes = cc_images.get("allowedMimes", "not set")
    cc_images["allowedMimes"] = list(_ALLOWED_IMAGE_MIMES)
    changes.append(f"  gateway.http.endpoints.chatCompletions.images.allowUrl: {old_allow} -> true")
    changes.append(
        f"  gateway.http.endpoints.chatCompletions.images.allowedMimes: "
        f"{old_mimes} -> {_ALLOWED_IMAGE_MIMES}"
    )

    # 8. Set agents.defaults.skipBootstrap = true
    old_sb = defaults.get("skipBootstrap", "not set")
    defaults["skipBootstrap"] = True
    changes.append(f"  agents.defaults.skipBootstrap: {old_sb} -> true")

    # 9. Enable /mcp and /plugins commands
    commands = _ensure_dict(config, "commands")
    old_mcp = commands.get("mcp", "not set")
    commands["mcp"] = True
    changes.append(f"  commands.mcp: {old_mcp} -> true")
    old_plugins = commands.get("plugins", "not set")
    commands["plugins"] = True
    changes.append(f"  commands.plugins: {old_plugins} -> true")

    # 10. Configure gateway port if not validly set
    old_port = gateway.get("port", "not set")
    if not _is_valid_port(old_port):
        gateway["port"] = _DEFAULT_GATEWAY_PORT
        changes.append(f"  gateway.port: {old_port} -> {_DEFAULT_GATEWAY_PORT}")
    else:
        changes.append(f"  gateway.port: {old_port} (already configured)")

    # Publish only after the full serialization succeeds; OpenClaw may read
    # this file while the gateway is running.
    try:
        write_config_atomically(config, source)
    except OSError as exc:
        print(f"Error: failed to write {config_path}: {exc}", file=sys.stderr)
        sys.exit(1)
    except ValueError:
        print(
            f"Error: failed to write {config_path}: "
            "the config cannot be stored as valid UTF-8 JSON",
            file=sys.stderr,
        )
        sys.exit(1)
    except RecursionError:
        print(
            f"Error: failed to write {config_path}: "
            "the config is nested too deeply to serialize",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"Updated {config_path}:")
    for c in changes:
        print(c)


if __name__ == "__main__":
    main(sys.argv[1:])
