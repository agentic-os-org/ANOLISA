#!/usr/bin/env python3
"""Reject version drift before building or packaging agent-memory."""

import argparse
import json
import tomllib
from pathlib import Path
from typing import Any


def _require_mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        # Keep ValueError so callers catching (OSError, ValueError, KeyError) handle shape errors.
        raise ValueError(f"{label}: expected a mapping")
    return value


def _loads_toml_object(text: str, label: str) -> dict[str, Any]:
    try:
        parsed = tomllib.loads(text)
    except RecursionError as exc:
        raise ValueError(f"{label}: TOML nesting depth exceeded") from exc
    return _require_mapping(parsed, label)


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except RecursionError as exc:
        raise ValueError(f"{label}: JSON nesting depth exceeded") from exc
    return _require_mapping(parsed, label)


def verify(root: Path) -> str:
    """Return the Cargo version after checking all shipped version declarations."""
    cargo = _loads_toml_object(
        (root / "Cargo.toml").read_text(encoding="utf-8"), "Cargo.toml"
    )
    package = _require_mapping(cargo.get("package"), "Cargo.toml [package]")
    if package.get("name") != "agent-memory":
        raise ValueError("expected agent-memory Cargo package")
    version = package.get("version")
    if (
        not isinstance(version, str)
        or not version
        or any(
            ord(ch) < 32
            or ord(ch) == 127
            or ch.isspace()
            or ch in ('"', "'", "\\", "@")
            for ch in version
        )
    ):
        raise ValueError("Cargo.toml [package].version must be a valid version string")
    for relative in (
        "adapters/agent-memory/manifest.json",
        "adapters/agent-memory/openclaw/package.json",
        "adapters/agent-memory/openclaw/openclaw.plugin.json",
        "config/mcp-server.json",
    ):
        if _read_json_object(root / relative, relative).get("version") != version:
            raise ValueError(f"{relative}: version does not match Cargo {version}")
    lock_rel = "adapters/agent-memory/openclaw/package-lock.json"
    lock = _read_json_object(root / lock_rel, lock_rel)
    packages = _require_mapping(lock.get("packages"), "plugin lockfile packages")
    root_package = _require_mapping(packages.get(""), 'plugin lockfile packages[""]')
    if lock.get("version") != version or root_package.get("version") != version:
        raise ValueError("plugin lockfile version does not match Cargo")
    for kind in ("rpm", "raw"):
        template = (root / "packaging/anolisa" / kind / "component.toml.in").read_text(
            encoding="utf-8"
        )
        raw_contract = _loads_toml_object(template, f"{kind} contract")
        raw_component = _require_mapping(
            raw_contract.get("component"), f"{kind} contract [component]"
        )
        if raw_component.get("version") != "@VERSION@":
            raise ValueError(
                f"{kind} contract: [component].version must use @VERSION@ placeholder"
            )
        contract = _loads_toml_object(
            template.replace("@VERSION@", version), f"{kind} contract"
        )
        component = _require_mapping(
            contract.get("component"), f"{kind} contract [component]"
        )
        if (
            component.get("name") != "agent-memory"
            or component.get("version") != version
        ):
            raise ValueError(
                f"{kind} contract: component identity does not match Cargo"
            )
    return version


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    try:
        print(verify(args.source))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"ERROR: {error}\n")
