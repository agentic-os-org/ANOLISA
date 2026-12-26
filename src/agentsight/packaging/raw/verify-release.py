#!/usr/bin/env python3
"""Validate AgentSight release metadata before raw packaging."""

from __future__ import annotations

import argparse
import re
import tomllib
from pathlib import Path


SEMVER = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
TARGET_SOURCES = {
    ("linux", "x86_64"): {
        "bin/agentsight",
        "bin/agentsight-enforcer",
        "bin/agentsight-start",
        "share/anolisa/agentsight/agentsight.service",
        "share/anolisa/agentsight/agentsight-enforcer.service",
    },
    ("macos", "aarch64"): {
        "bin/agentsight",
    },
}

TARGET_SOURCES[("linux", "aarch64")] = TARGET_SOURCES[("linux", "x86_64")]


def read_toml(path: Path) -> dict[str, object]:
    """Read one TOML document with path-aware errors."""
    if path.is_symlink():
        raise SystemExit(f"ERROR: refusing to read symlinked TOML file: {path}")
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise SystemExit(f"ERROR: cannot read {path}: {error}") from error


def _validate_layout_source(source: object, contract_path: Path) -> str:
    if not isinstance(source, str) or not source.strip():
        raise SystemExit(f"ERROR: {contract_path} contains a layout entry without a valid source")
    if source.startswith("/") or "\\" in source:
        raise SystemExit(f"ERROR: {contract_path} contains unsafe layout source path: {source!r}")
    parts = source.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise SystemExit(f"ERROR: {contract_path} contains invalid layout source path: {source!r}")
    return source


def verify_release(root: Path, contract_path: Path, os_name: str, arch: str) -> str:
    """Return the synchronized version after validating the raw contract."""
    target = (os_name, arch)
    if target not in TARGET_SOURCES:
        raise SystemExit(f"ERROR: unsupported AgentSight raw target: {os_name}-{arch}")

    cargo = read_toml(root / "Cargo.toml")
    package = cargo.get("package")
    source_version = package.get("version") if isinstance(package, dict) else None
    if not isinstance(source_version, str) or SEMVER.fullmatch(source_version) is None:
        raise SystemExit(f"ERROR: {root / 'Cargo.toml'} has no valid package version")

    contract = read_toml(contract_path)
    component = contract.get("component")
    if not isinstance(component, dict):
        raise SystemExit(f"ERROR: {contract_path} has no [component] table")
    if component.get("name") != "agentsight":
        raise SystemExit(f"ERROR: {contract_path} is not an agentsight contract")
    contract_version = component.get("version")
    if contract_version != source_version:
        raise SystemExit(
            f"ERROR: {contract_path} version {contract_version!r} does not match "
            f"Cargo.toml version {source_version}"
        )

    platform = component.get("platform")
    operating_systems = platform.get("os") if isinstance(platform, dict) else None
    architectures = platform.get("arch") if isinstance(platform, dict) else None
    if not isinstance(operating_systems, list) or os_name not in operating_systems:
        raise SystemExit(f"ERROR: {contract_path} does not support target OS {os_name}")
    if not isinstance(architectures, list) or arch not in architectures:
        raise SystemExit(f"ERROR: {contract_path} does not support target architecture {arch}")

    layout = component.get("layout")
    files = layout.get("files") if isinstance(layout, dict) else None
    if not isinstance(files, list):
        raise SystemExit(f"ERROR: {contract_path} has no component layout files")
    sources: set[str] = set()
    for row in files:
        if not isinstance(row, dict):
            raise SystemExit(f"ERROR: {contract_path} contains a non-table component layout entry")
        source = _validate_layout_source(row.get("source"), contract_path)
        if source in sources:
            raise SystemExit(f"ERROR: {contract_path} contains duplicate layout source: {source}")
        sources.add(source)
    missing_sources = sorted(TARGET_SOURCES[target] - sources)
    if missing_sources:
        raise SystemExit(
            f"ERROR: {contract_path} is missing packaged layout sources: "
            + ", ".join(missing_sources)
        )

    return source_version


def parse_args() -> argparse.Namespace:
    """Parse source, contract, and target identity arguments."""
    parser = argparse.ArgumentParser()
    parser.add_argument("source_root", type=Path)
    parser.add_argument("contract", type=Path)
    parser.add_argument("--os", choices=("linux", "macos"), required=True)
    parser.add_argument("--arch", choices=("x86_64", "aarch64"), required=True)
    return parser.parse_args()


def main() -> int:
    """Print the verified AgentSight release version."""
    args = parse_args()
    target = (args.os, args.arch)
    if target not in TARGET_SOURCES:
        raise SystemExit(f"ERROR: unsupported AgentSight raw target: {args.os}-{args.arch}")
    if args.contract.is_symlink():
        raise SystemExit(f"ERROR: refusing to read symlinked TOML file: {args.contract}")
    print(
        verify_release(
            args.source_root.resolve(),
            args.contract.resolve(),
            args.os,
            args.arch,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
