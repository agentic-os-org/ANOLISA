#!/usr/bin/env python3
"""Render installation descriptors from the selected final binary directory."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path


def _check_regular_source(source: Path) -> None:
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"descriptor source must be a regular non-symlink file: {source}")


def _check_destination(destination: Path) -> None:
    for current in (destination, *destination.parents):
        if current.is_symlink():
            raise ValueError(f"descriptor destination path must not be a symlink: {current}")
        if current != destination and current.exists() and not current.is_dir():
            raise ValueError(f"descriptor destination ancestor is not a directory: {current}")
    if destination.exists() and not destination.is_file():
        raise ValueError(f"descriptor destination is not a regular file: {destination}")


def _write_utf8_atomic(destination: Path, content: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=destination.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.chmod(0o644)
        os.replace(tmp_path, destination)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def render(kind: str, source: Path, destination: Path, bindir: Path) -> None:
    """Keep DESTDIR out of commands used after installation."""
    _check_regular_source(source)
    _check_destination(destination)
    raw_text = source.read_text(encoding="utf-8")
    if kind == "mcp":
        descriptor = json.loads(raw_text)
        if not isinstance(descriptor, dict):
            raise ValueError(f"MCP descriptor must be a JSON object: {source}")
        descriptor["command"] = str(bindir / "agent-memory")
        content = json.dumps(descriptor, ensure_ascii=False, indent=2) + "\n"
    else:
        content = raw_text.replace("{bindir}", str(bindir))
    _write_utf8_atomic(destination, content)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("mcp", "systemd"))
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("bindir", type=Path)
    args = parser.parse_args()
    try:
        render(args.kind, args.source, args.destination, args.bindir)
    except (OSError, ValueError) as error:
        parser.exit(1, f"ERROR: {error}\n")
