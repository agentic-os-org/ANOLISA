#!/usr/bin/env python3
"""Reject version drift before building or packaging agent-memory."""

import argparse
import json
import re
import tomllib
from pathlib import Path


def require_object(value: object, field: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{field}: expected an object")
    return value


def read_manifest(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text) if path.suffix == ".json" else tomllib.loads(text)
    except RecursionError as error:
        raise ValueError(f"{path}: manifest nesting too deep") from error
    return require_object(data, str(path))


def verify(root: Path) -> str:
    """Return the Cargo version after checking all shipped version declarations."""
    cargo = read_manifest(root / "Cargo.toml")
    package = require_object(cargo.get("package"), "Cargo.toml package")
    if package.get("name") != "agent-memory":
        raise ValueError("expected agent-memory Cargo package")
    version = package.get("version")
    # The same version is substituted in TOML and in sed replacement strings.
    if not isinstance(version, str) or not re.fullmatch(r"[0-9A-Za-z.+-]+", version):
        raise ValueError("invalid Cargo version")
    for relative in (
        "adapters/agent-memory/manifest.json",
        "adapters/agent-memory/openclaw/package.json",
        "adapters/agent-memory/openclaw/openclaw.plugin.json",
        "config/mcp-server.json",
    ):
        if read_manifest(root / relative).get("version") != version:
            raise ValueError(f"{relative}: version does not match Cargo {version}")
    lock = read_manifest(root / "adapters/agent-memory/openclaw/package-lock.json")
    packages = require_object(lock.get("packages"), "package-lock.json packages")
    plugin = require_object(packages.get(""), "package-lock.json root package")
    if lock.get("version") != version or plugin.get("version") != version:
        raise ValueError("plugin lockfile version does not match Cargo")
    cargo_lock_path = root / "Cargo.lock"
    if not cargo_lock_path.is_file():
        raise ValueError("Cargo.lock: missing manifest")
    cargo_lock = read_manifest(cargo_lock_path)
    locked_packages = cargo_lock.get("package")
    if not isinstance(locked_packages, list):
        raise ValueError("Cargo.lock package: expected an array")
    if not all(isinstance(package, dict) for package in locked_packages):
        raise ValueError("Cargo.lock package: expected an array of tables")
    memory_packages = [
        package for package in locked_packages if package.get("name") == "agent-memory"
    ]
    if not memory_packages:
        raise ValueError("Cargo.lock: missing agent-memory package")
    if len(memory_packages) > 1:
        raise ValueError("Cargo.lock: multiple agent-memory packages")
    if memory_packages[0].get("version") != version:
        raise ValueError(f"Cargo.lock: agent-memory version does not match Cargo {version}")
    for kind in ("rpm", "raw"):
        path = root / "packaging/anolisa" / kind / "component.toml.in"
        template = path.read_text(encoding="utf-8")
        try:
            component = require_object(tomllib.loads(template).get("component"), f"{kind} component")
            if component.get("version") != "@VERSION@":
                raise ValueError(f"{kind} contract: component.version must be @VERSION@")
            contract = tomllib.loads(template.replace("@VERSION@", version))
        except RecursionError as error:
            raise ValueError(f"{path}: manifest nesting too deep") from error
        rendered = require_object(contract.get("component"), f"{kind} component")
        if rendered.get("name") != "agent-memory" or rendered.get("version") != version:
            raise ValueError(f"{kind} contract: component identity does not match Cargo")
    return version


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    try:
        print(verify(args.source))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"ERROR: {error}\n")
