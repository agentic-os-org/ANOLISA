#!/usr/bin/env python3
"""Verify that prebuilt cosh-ng binaries match the requested target."""

from __future__ import annotations

import argparse
import hashlib
import struct
import tomllib
from pathlib import Path


ELF_MACHINES = {
    "x86_64": 62,
    "aarch64": 183,
}
MACHO_CPUS = {
    "x86_64": 0x01000007,
    "aarch64": 0x0100000C,
}
ELF64_HEADER_SIZE = 64
ELF64_PHDR_SIZE = 56
ELF64_DYNAMIC_ENTRY_SIZE = 16


def verify_build_metadata(
    path: Path,
    version: str,
    os_name: str,
    arch: str,
    binaries: list[Path],
) -> None:
    """Verify build identity and bind it to the supplied binary bytes."""
    try:
        with path.open("rb") as stream:
            metadata = tomllib.load(stream)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"cannot read build metadata: {error}") from error

    expected_identity = {
        "version": version,
        "target_os": os_name,
        "target_arch": arch,
    }
    for key, expected in expected_identity.items():
        actual = metadata.get(key)
        if actual != expected:
            raise ValueError(f"{key} {actual!r} does not match {expected!r}")

    hashes = metadata.get("binaries")
    if not isinstance(hashes, dict):
        raise ValueError("missing [binaries] SHA-256 table")
    expected_names = {binary.name for binary in binaries}
    unexpected = sorted(set(hashes) - expected_names)
    if unexpected:
        raise ValueError(f"unexpected binaries in metadata: {', '.join(unexpected)}")
    for binary in binaries:
        expected_hash = hashes.get(binary.name)
        if not isinstance(expected_hash, str):
            raise ValueError(f"missing SHA-256 for {binary.name}")
        try:
            actual_hash = hashlib.sha256(binary.read_bytes()).hexdigest()
        except OSError as error:
            raise ValueError(f"cannot hash {binary.name}: {error}") from error
        if expected_hash.lower() != actual_hash:
            raise ValueError(f"SHA-256 for {binary.name} does not match build metadata")


def elf_needed(blob: bytes) -> list[str]:
    """Collect the DT_NEEDED names of a 64-bit little-endian ELF binary."""
    if len(blob) < ELF64_HEADER_SIZE:
        raise ValueError("ELF header is truncated")
    phoff, phentsize, phnum = struct.unpack_from("<Q14xHH", blob, 32)
    if phnum == 0:
        if phoff != 0 or phentsize != 0:
            raise ValueError("program header table is missing")
        return []
    if phentsize != ELF64_PHDR_SIZE:
        raise ValueError("invalid program header entry size")
    if phoff < ELF64_HEADER_SIZE:
        raise ValueError("program header table overlaps ELF header")
    if phoff > len(blob) or phnum * phentsize > len(blob) - phoff:
        raise ValueError("program header table is truncated")
    dynamic = None
    load_segments = []
    for index in range(phnum):
        offset = phoff + index * phentsize
        p_type, _, p_offset, p_vaddr, _, p_filesz = struct.unpack_from(
            "<II4Q", blob, offset
        )
        if p_type == 2:  # PT_DYNAMIC
            if dynamic is not None:
                raise ValueError("multiple PT_DYNAMIC segments")
            dynamic = (p_offset, p_filesz)
        elif p_type == 1:  # PT_LOAD
            load_segments.append((p_offset, p_vaddr, p_filesz))
    if dynamic is None:
        return []

    offset, size = dynamic
    if size % ELF64_DYNAMIC_ENTRY_SIZE != 0:
        raise ValueError("dynamic segment size is not a multiple of 16")
    if offset > len(blob) or size > len(blob) - offset:
        raise ValueError("dynamic segment is truncated")
    entries = []
    strtab = None
    strtab_size = None
    terminated = False
    for position in range(offset, offset + size, ELF64_DYNAMIC_ENTRY_SIZE):
        tag, value = struct.unpack_from("<qQ", blob, position)
        if tag == 0:  # DT_NULL
            terminated = True
            break
        if tag == 1:  # DT_NEEDED
            entries.append(value)
        elif tag == 5:  # DT_STRTAB
            strtab = value
        elif tag == 10:  # DT_STRSZ
            strtab_size = value
    if not terminated:
        raise ValueError("dynamic segment is missing DT_NULL")
    if not entries:
        return []
    if strtab is None:
        raise ValueError("DT_NEEDED entries without a string table")
    if strtab_size is None:
        raise ValueError("DT_NEEDED entries without a string table size")

    base = None
    limit = None
    for p_offset, p_vaddr, p_filesz in load_segments:
        if p_vaddr <= strtab < p_vaddr + p_filesz:
            if p_offset > len(blob) or p_filesz > len(blob) - p_offset:
                raise ValueError("loadable segment containing DT_STRTAB is truncated")
            if strtab_size > p_vaddr + p_filesz - strtab:
                raise ValueError("string table extends outside loadable segment")
            base = p_offset + strtab - p_vaddr
            limit = base + strtab_size
            break
    if base is None or limit is None:
        raise ValueError("DT_STRTAB is outside every loadable segment")

    names = []
    for entry in entries:
        start = base + entry
        if start >= limit:
            raise ValueError("DT_NEEDED name is outside the string table")
        end = blob.find(b"\0", start, limit)
        if end < 0:
            raise ValueError("DT_NEEDED name is outside the string table")
        names.append(blob[start:end].decode("utf-8", "replace"))
    return names


def validate_elf_header(header: bytes, path: Path) -> int:
    """Validate ELF identity fields and return the file machine."""
    if len(header) < 20 or header[:4] != b"\x7fELF":
        raise ValueError("not an ELF binary")
    if header[4] != 2:
        raise ValueError("not a 64-bit ELF binary")
    if header[5] != 1:
        raise ValueError("not a little-endian ELF binary")
    if len(header) < ELF64_HEADER_SIZE:
        raise ValueError("ELF header is truncated")
    if header[6] != 1:
        raise ValueError("invalid ELF identification version")
    e_type = struct.unpack_from("<H", header, 16)[0]
    if e_type not in (2, 3):
        raise ValueError(f"not an executable ELF type: {e_type}")
    e_version = struct.unpack_from("<I", header, 20)[0]
    e_ehsize = struct.unpack_from("<H", header, 52)[0]
    if e_version != 1 or e_ehsize != 64:
        raise ValueError("invalid ELF header version or size")
    return struct.unpack_from("<H", header, 18)[0]


def verify_elf(path: Path, arch: str) -> None:
    """Verify one 64-bit little-endian ELF binary's architecture and linkage."""
    blob = path.read_bytes()
    header = blob[:ELF64_HEADER_SIZE]
    machine = validate_elf_header(header, path)
    if machine != ELF_MACHINES[arch]:
        raise ValueError(f"ELF machine {machine} does not match {arch}")
    linked = [
        name
        for name in elf_needed(blob)
        if name.startswith(("libssl.so", "libcrypto.so"))
    ]
    if linked:
        raise ValueError(
            f"dynamically links OpenSSL ({', '.join(linked)}); "
            "cosh-ng must be built with rustls rather than native-tls"
        )


def verify_macho(path: Path, arch: str) -> None:
    """Verify one thin 64-bit Mach-O binary's architecture."""
    with path.open("rb") as stream:
        header = stream.read(32)
    if len(header) < 4:
        raise ValueError("Mach-O header is truncated")
    if header[:4] == b"\xcf\xfa\xed\xfe":
        byte_order = "<"
    elif header[:4] == b"\xfe\xed\xfa\xcf":
        byte_order = ">"
    else:
        raise ValueError("not a thin 64-bit Mach-O binary")
    if len(header) < 32:
        raise ValueError("Mach-O header is truncated")
    cpu = struct.unpack_from(f"{byte_order}I", header, 4)[0]
    if cpu != MACHO_CPUS[arch]:
        raise ValueError(f"Mach-O CPU {cpu:#x} does not match {arch}")


def parse_args() -> argparse.Namespace:
    """Parse target identity and binary paths."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--os", choices=("linux", "macos"), required=True)
    parser.add_argument("--arch", choices=tuple(ELF_MACHINES), required=True)
    parser.add_argument("--metadata", type=Path)
    parser.add_argument("--component-version")
    parser.add_argument("binaries", nargs="+", type=Path)
    args = parser.parse_args()
    if (args.metadata is None) != (args.component_version is None):
        parser.error("--metadata and --component-version must be supplied together")
    return args


def main() -> int:
    """Validate all supplied binaries without executing cross-target code."""
    args = parse_args()
    verifier = verify_elf if args.os == "linux" else verify_macho
    for path in args.binaries:
        if not path.is_file():
            raise SystemExit(f"ERROR: missing binary: {path}")
        try:
            verifier(path, args.arch)
        except (OSError, ValueError) as error:
            raise SystemExit(f"ERROR: {path}: {error}") from error
    if args.metadata is not None:
        try:
            verify_build_metadata(
                args.metadata,
                args.component_version,
                args.os,
                args.arch,
                args.binaries,
            )
        except ValueError as error:
            raise SystemExit(f"ERROR: {args.metadata}: {error}") from error
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
