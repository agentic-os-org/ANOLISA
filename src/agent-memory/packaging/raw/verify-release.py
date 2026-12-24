#!/usr/bin/env python3
"""Reject version drift before building or packaging agent-memory."""

from __future__ import annotations

import argparse
import json
import tomllib
from pathlib import Path


def _read_utf8_regular(path: Path, label: str) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be a regular non-symlink file: {path}")
    return path.read_text(encoding="utf-8")


def _expect_mapping(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    return value


def verify(root: Path) -> str:
    """Return the Cargo version after checking all shipped version declarations."""
    cargo = _expect_mapping(
        tomllib.loads(_read_utf8_regular(root / "Cargo.toml", "Cargo.toml")),
        "Cargo.toml",
    )
    package = _expect_mapping(cargo["package"], "Cargo.toml package")
    if package["name"] != "agent-memory":
        raise ValueError("expected agent-memory Cargo package")
    version = package["version"]
    if not isinstance(version, str) or not version:
        raise ValueError(f"Cargo.toml package version must be a non-empty string: {version!r}")
    for relative in (
        "adapters/agent-memory/manifest.json",
        "adapters/agent-memory/openclaw/package.json",
        "adapters/agent-memory/openclaw/openclaw.plugin.json",
        "config/mcp-server.json",
    ):
        manifest = _expect_mapping(
            json.loads(_read_utf8_regular(root / relative, relative)),
            relative,
        )
        if manifest["version"] != version:
            raise ValueError(f"{relative}: version does not match Cargo {version}")
    lock_rel = "adapters/agent-memory/openclaw/package-lock.json"
    lock = _expect_mapping(
        json.loads(_read_utf8_regular(root / lock_rel, lock_rel)),
        lock_rel,
    )
    lock_packages = _expect_mapping(lock["packages"], f"{lock_rel} packages")
    root_lock_pkg = _expect_mapping(lock_packages[""], f"{lock_rel} root package")
    if lock["version"] != version or root_lock_pkg["version"] != version:
        raise ValueError("plugin lockfile version does not match Cargo")
    for kind in ("rpm", "raw"):
        template_rel = f"packaging/anolisa/{kind}/component.toml.in"
        template_text = _read_utf8_regular(root / template_rel, template_rel)
        if "@VERSION@" not in template_text:
            raise ValueError(f"{kind} contract template is missing @VERSION@ placeholder")
        contract = _expect_mapping(
            tomllib.loads(template_text.replace("@VERSION@", version)),
            template_rel,
        )
        component = _expect_mapping(contract["component"], f"{kind} contract component")
        if component["name"] != "agent-memory" or component["version"] != version:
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
