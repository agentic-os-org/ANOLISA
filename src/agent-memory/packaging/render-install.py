#!/usr/bin/env python3
"""Render installation descriptors from the selected final binary directory."""

import argparse
import json
import os
import stat
import tempfile
from pathlib import Path


def _replace_text(destination: Path, content: str) -> None:
    """Atomically replace a descriptor without truncating an existing install."""
    mode = 0o644
    try:
        existing = destination.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None and stat.S_ISREG(existing.st_mode):
        mode = stat.S_IMODE(existing.st_mode)
    fd, temporary = tempfile.mkstemp(
        dir=destination.parent, prefix=f".{destination.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, destination)
    finally:
        Path(temporary).unlink(missing_ok=True)


def render(kind: str, source: Path, destination: Path, bindir: Path) -> None:
    """Keep DESTDIR out of commands used after installation."""
    if kind == "mcp":
        descriptor = json.loads(source.read_text(encoding="utf-8"))
        descriptor["command"] = str(bindir / "agent-memory")
        content = json.dumps(descriptor, ensure_ascii=False, indent=2) + "\n"
    else:
        content = source.read_text(encoding="utf-8").replace("{bindir}", str(bindir))
    _replace_text(destination, content)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("mcp", "systemd"))
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("bindir", type=Path)
    args = parser.parse_args()
    render(args.kind, args.source, args.destination, args.bindir)
