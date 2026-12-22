#!/usr/bin/env python3
"""Validate skillfs release identity and bundled skill entry point."""

from __future__ import annotations

import argparse
import re
import tomllib
from pathlib import Path

SEMVER_RE = re.compile(
    r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
)


def _load_toml(path: Path) -> dict[str, object]:
    if path.is_symlink():
        raise ValueError(f"refusing to read symlinked TOML file: {path}")
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"cannot read TOML file {path}: {error}") from error
    if not isinstance(data, dict):
        raise ValueError(f"TOML root must be a table: {path}")
    return data


def _require_table(mapping: dict[str, object], key: str, label: str) -> dict[str, object]:
    value = mapping.get(key)
    if not isinstance(value, dict):
        raise ValueError(f"{label} is missing table [{key}]")
    return value


def verify(root: Path, contract_path: Path, os_name: str, arch: str) -> str:
    """Reject mismatched versions, unsupported targets, or a missing bundled skill."""
    workspace = _load_toml(root / "Cargo.toml")
    workspace_table = _require_table(workspace, "workspace", str(root / "Cargo.toml"))
    package_table = _require_table(workspace_table, "package", str(root / "Cargo.toml"))
    version = package_table.get("version")
    if not isinstance(version, str) or SEMVER_RE.fullmatch(version) is None:
        raise ValueError(f"invalid workspace version: {version!r}")

    contract = _load_toml(contract_path)
    component = _require_table(contract, "component", str(contract_path))
    if component.get("name") != "skillfs" or component.get("version") != version:
        raise ValueError("raw contract identity does not match skillfs workspace")
    platform = _require_table(component, "platform", str(contract_path))
    supported_os = platform.get("os")
    supported_arch = platform.get("arch")
    if not isinstance(supported_os, list) or os_name not in supported_os:
        raise ValueError(f"raw contract does not support {os_name}/{arch}")
    if not isinstance(supported_arch, list) or arch not in supported_arch:
        raise ValueError(f"raw contract does not support {os_name}/{arch}")
    layout = _require_table(component, "layout", str(contract_path))
    if layout.get("modes") != ["system"]:
        raise ValueError("skillfs requires system install mode")

    rpm_path = root / "packaging/anolisa/rpm/component.toml"
    rpm = _load_toml(rpm_path)
    rpm_component = _require_table(rpm, "component", str(rpm_path))
    if rpm_component.get("name") != "skillfs" or rpm_component.get("version") != version:
        raise ValueError("RPM component identity does not match workspace")

    bundled_skill = root / "docs/skills/skillfs-mount/SKILL.md"
    if bundled_skill.is_symlink():
        raise ValueError(f"bundled skillfs-mount/SKILL.md must not be a symlink: {bundled_skill}")
    if not bundled_skill.is_file():
        raise ValueError("missing bundled skillfs-mount/SKILL.md")
    return version


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_root", type=Path)
    parser.add_argument("contract", type=Path)
    parser.add_argument("--os", required=True)
    parser.add_argument("--arch", required=True)
    args = parser.parse_args()
    try:
        print(verify(args.source_root, args.contract, args.os, args.arch))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"ERROR: {error}\n")


if __name__ == "__main__":
    main()
