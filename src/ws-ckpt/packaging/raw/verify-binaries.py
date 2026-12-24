#!/usr/bin/env python3
"""Validate ws-ckpt ELF architecture and hash-bound build metadata."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import re
import struct
import tomllib

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def verify(binary: Path, arch: str, metadata: Path | None, version: str) -> None:
    """Inspect binary bytes without executing a cross-compiled program."""
    if binary.is_symlink() or not binary.is_file():
        raise ValueError(f"binary must be a regular non-symlink file: {binary}")
    with binary.open("rb") as handle:
        header = handle.read(64)
        if len(header) < 64 or header[:6] != b"\x7fELF\x02\x01":
            raise ValueError(f"not a 64-bit little-endian ELF executable: {binary}")
        if struct.unpack_from("<H", header, 18)[0] != {"x86_64": 62, "aarch64": 183}[arch]:
            raise ValueError(f"ELF architecture does not match {arch}: {binary}")
        digest = None
        if metadata is not None:
            handle.seek(0)
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
    if metadata is not None:
        if metadata.is_symlink() or not metadata.is_file():
            raise ValueError(f"build metadata must be a regular non-symlink file: {metadata}")
        build = tomllib.loads(metadata.read_text(encoding="utf-8"))
        if not isinstance(build, dict):
            raise ValueError("build metadata must be a TOML table")
        for key, expected in (("version", version), ("target_os", "linux"), ("target_arch", arch)):
            if build[key] != expected:
                raise ValueError(f"build metadata {key} does not match {expected}")
        binaries = build["binaries"]
        if not isinstance(binaries, dict):
            raise ValueError("build metadata binaries must be a TOML table")
        if set(binaries.keys()) != {"ws-ckpt"}:
            raise ValueError("build metadata binaries must declare only ws-ckpt")
        expected_hash = binaries["ws-ckpt"]
        if not isinstance(expected_hash, str) or not _SHA256_RE.fullmatch(expected_hash):
            raise ValueError("build metadata ws-ckpt SHA-256 must be a 64-character hex string")
        if expected_hash.lower() != digest:
            raise ValueError("ws-ckpt SHA-256 does not match build metadata")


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
