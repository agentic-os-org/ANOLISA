#!/usr/bin/env python3
"""Validate skillfs ELF architecture and hash-bound build metadata."""

from __future__ import annotations

import argparse
import hashlib
import re
import struct
import tomllib
from pathlib import Path

ELF_MACHINES = {"x86_64": 62, "aarch64": 183}
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def verify(binary: Path, arch: str, metadata: Path | None, version: str) -> None:
    """Inspect binary bytes without executing a cross-compiled program."""
    if arch not in ELF_MACHINES:
        raise ValueError(f"unsupported architecture: {arch}")
    if binary.is_symlink():
        raise ValueError(f"refusing to verify symlinked binary: {binary}")
    if not binary.is_file():
        raise ValueError(f"missing binary file: {binary}")
    with binary.open("rb") as stream:
        header = stream.read(64)
    if len(header) < 64 or header[:6] != b"\x7fELF\x02\x01":
        raise ValueError(f"not a 64-bit little-endian ELF executable: {binary}")
    if struct.unpack_from("<H", header, 18)[0] != ELF_MACHINES[arch]:
        raise ValueError(f"ELF architecture does not match {arch}: {binary}")
    if metadata is not None:
        if metadata.is_symlink():
            raise ValueError(f"refusing to read symlinked build metadata: {metadata}")
        try:
            with metadata.open("rb") as stream:
                build = tomllib.load(stream)
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
            raise ValueError(f"cannot read build metadata {metadata}: {error}") from error
        for key, expected in (("version", version), ("target_os", "linux"), ("target_arch", arch)):
            if build.get(key) != expected:
                raise ValueError(f"build metadata {key} does not match {expected}")
        binaries = build.get("binaries")
        if not isinstance(binaries, dict):
            raise ValueError("build metadata is missing [binaries] table")
        unexpected = sorted(set(binaries) - {"skillfs"})
        if unexpected:
            raise ValueError(f"unexpected binaries in build metadata: {', '.join(unexpected)}")
        expected_hash = binaries.get("skillfs")
        if not isinstance(expected_hash, str) or SHA256_RE.fullmatch(expected_hash) is None:
            raise ValueError("invalid or missing skillfs SHA-256 in build metadata")
        with binary.open("rb") as stream:
            actual_hash = hashlib.file_digest(stream, "sha256").hexdigest()
        if expected_hash.lower() != actual_hash:
            raise ValueError("skillfs SHA-256 does not match build metadata")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--arch", required=True, choices=("x86_64", "aarch64"))
    parser.add_argument("--metadata", type=Path)
    parser.add_argument("--component-version", required=True)
    args = parser.parse_args()
    try:
        verify(args.binary, args.arch, args.metadata, args.component_version)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"ERROR: {error}\n")


if __name__ == "__main__":
    main()
