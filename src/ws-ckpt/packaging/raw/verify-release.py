#!/usr/bin/env python3
"""Validate ws-ckpt release identity and runtime plugin entry points."""

from __future__ import annotations

import argparse
import json
from pathlib import Path, PurePosixPath
import re
import tomllib


def _read_utf8_regular(path: Path, label: str) -> str:
    """Read a regular non-symlink file strictly as UTF-8."""
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be a regular non-symlink file: {path}")
    return path.read_text(encoding="utf-8")


def _expect_mapping(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    return value


def _expect_str_list(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{label} must be a list of strings")
    return value


def _validate_plugin_entry(plugin: Path, entry: object) -> None:
    """Verify an OpenClaw entry is a relative regular file inside plugin without symlinks."""
    if not isinstance(entry, str) or not entry:
        raise ValueError(f"missing or unsafe OpenClaw entry: {entry!r}")
    rel = PurePosixPath(entry)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise ValueError(f"missing or unsafe OpenClaw entry: {entry}")
    plugin_resolved = plugin.resolve()
    current = plugin
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"OpenClaw entry must not traverse symlinks: {entry}")
    source = current.resolve()
    if not source.is_relative_to(plugin_resolved) or not current.is_file():
        raise ValueError(f"missing or unsafe OpenClaw entry: {entry}")


def verify(root: Path, contract_path: Path, os_name: str, arch: str) -> str:
    """Reject mismatched versions, unsupported targets, or missing plugin entries."""
    workspace = _expect_mapping(
        tomllib.loads(_read_utf8_regular(root / "src/Cargo.toml", "src/Cargo.toml")),
        "src/Cargo.toml",
    )
    ws_section = _expect_mapping(workspace["workspace"], "workspace")
    ws_package = _expect_mapping(ws_section["package"], "workspace.package")
    version = ws_package["version"]
    if not isinstance(version, str) or (
        re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version)
        is None
    ):
        raise ValueError(f"invalid workspace version: {version!r}")

    contract = _expect_mapping(
        tomllib.loads(_read_utf8_regular(contract_path, "raw contract")),
        "raw contract",
    )
    component = _expect_mapping(contract["component"], "contract.component")
    if component["name"] != "ws-ckpt" or component["version"] != version:
        raise ValueError("raw contract identity does not match ws-ckpt workspace")
    platform = _expect_mapping(component["platform"], "contract.component.platform")
    supported_os = _expect_str_list(platform["os"], "contract.component.platform.os")
    supported_arch = _expect_str_list(platform["arch"], "contract.component.platform.arch")
    if os_name not in supported_os or arch not in supported_arch:
        raise ValueError(f"raw contract does not support {os_name}/{arch}")
    layout = _expect_mapping(component["layout"], "contract.component.layout")
    if layout["modes"] != ["system"]:
        raise ValueError("ws-ckpt requires system install mode")

    rpm = _expect_mapping(
        tomllib.loads(
            _read_utf8_regular(
                root / "packaging/anolisa/rpm/component.toml",
                "packaging/anolisa/rpm/component.toml",
            )
        ),
        "rpm component.toml",
    )
    rpm_component = _expect_mapping(rpm["component"], "rpm.component")
    if rpm_component["name"] != "ws-ckpt" or rpm_component["version"] != version:
        raise ValueError("RPM component identity does not match workspace")

    plugin = root / "src/plugins/openclaw"
    if plugin.is_symlink() or not plugin.is_dir():
        raise ValueError(f"OpenClaw plugin directory must be a non-symlink directory: {plugin}")
    package = _expect_mapping(
        json.loads(_read_utf8_regular(plugin / "package.json", "OpenClaw package.json")),
        "OpenClaw package.json",
    )
    if package["version"] != version:
        raise ValueError("OpenClaw package version does not match workspace")
    lock = _expect_mapping(
        json.loads(_read_utf8_regular(plugin / "package-lock.json", "OpenClaw package-lock.json")),
        "OpenClaw package-lock.json",
    )
    lock_packages = _expect_mapping(lock["packages"], "OpenClaw package-lock.json packages")
    root_lock_pkg = _expect_mapping(lock_packages[""], "OpenClaw package-lock.json root package")
    if lock["version"] != version or root_lock_pkg["version"] != version:
        raise ValueError("OpenClaw lock version does not match workspace")
    descriptor = _expect_mapping(
        json.loads(
            _read_utf8_regular(plugin / "openclaw.plugin.json", "OpenClaw openclaw.plugin.json")
        ),
        "OpenClaw openclaw.plugin.json",
    )
    if descriptor["id"] != "ws-ckpt":
        raise ValueError("OpenClaw plugin ID must be ws-ckpt")
    openclaw_cfg = _expect_mapping(package["openclaw"], "OpenClaw package.json openclaw")
    extensions = _expect_str_list(openclaw_cfg["extensions"], "OpenClaw extensions")
    for entry in [package["main"], *extensions]:
        _validate_plugin_entry(plugin, entry)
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
