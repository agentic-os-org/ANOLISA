#!/usr/bin/env python3
"""Validate skillfs ELF architecture and hash-bound build metadata."""

from __future__ import annotations

import argparse
import hashlib
import struct
import tomllib
from pathlib import Path


def verify_build_metadata(
    metadata_path: Path,
    version: str,
    os_name: str,
    arch: str,
    binaries: list[Path],
) -> None:
    """Verify build identity and bind it to the supplied binary bytes."""
    try:
        with metadata_path.open("rb") as stream:
            build = tomllib.load(stream)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"cannot read build metadata: {error}") from error

    for key, expected in (("version", version), ("target_os", os_name), ("target_arch", arch)):
        actual = build.get(key)
        if actual != expected:
            raise ValueError(f"build metadata {key} does not match {expected}")

    hashes = build.get("binaries")
    if not isinstance(hashes, dict):
        raise ValueError("build metadata has no valid [binaries] table")
    expected_names = {binary.name for binary in binaries}
    unexpected = sorted(set(hashes) - expected_names)
    if unexpected:
        raise ValueError(f"unexpected binaries in build metadata: {', '.join(unexpected)}")
    for binary in binaries:
        expected_hash = hashes.get(binary.name)
        if not isinstance(expected_hash, str):
            raise ValueError(f"missing SHA-256 for {binary.name} in build metadata")
        try:
            actual_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
        except OSError as error:
            raise ValueError(f"cannot hash {binary.name}: {error}") from error
        if expected_hash.lower() != actual_hash:
            raise ValueError(f"{binary.name} SHA-256 does not match build metadata")


def verify(binary: Path, arch: str, metadata: Path | None, version: str) -> None:
    """Inspect binary bytes without executing a cross-compiled program."""
    blob = binary.read_bytes()
    if len(blob) < 64 or blob[:6] != b"\x7fELF\x02\x01":
        raise ValueError(f"not a 64-bit little-endian ELF executable: {binary}")
    if struct.unpack_from("<H", blob, 18)[0] != {"x86_64": 62, "aarch64": 183}[arch]:
        raise ValueError(f"ELF architecture does not match {arch}: {binary}")
    if metadata is not None:
        verify_build_metadata(metadata, version, "linux", arch, [binary])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--arch", required=True, choices=("x86_64", "aarch64"))
    parser.add_argument("--metadata", type=Path)
    parser.add_argument("--component-version", required=True)
    args = parser.parse_args()
    try:
        verify(args.binary, args.arch, args.metadata, args.component_version)
    except (OSError, ValueError) as error:
        parser.exit(1, f"ERROR: {error}\n")


if __name__ == "__main__":
    main()
