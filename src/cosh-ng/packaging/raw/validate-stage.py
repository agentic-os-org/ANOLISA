#!/usr/bin/env python3
"""Validate the raw package stage root before package.sh writes into it."""

from __future__ import annotations

import os
import re
import stat
import sys
from pathlib import Path

_JUNCTION_REPARSE_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def is_link(path: Path) -> bool:
    """Return True if path is a symlink or Windows NTFS directory junction."""
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None:
        try:
            if is_junction():
                return True
        except OSError:
            return False
        return False
    if os.name == "nt":
        try:
            return (
                getattr(path.lstat(), "st_reparse_tag", 0)
                == _JUNCTION_REPARSE_TAG
            )
        except OSError:
            return False
    return False


def normalize_stage_root(value: str) -> Path:
    """Validate path syntax and return the normalized stage root."""
    if not value:
        raise ValueError("DESTDIR is required by stage")
    separators = r"[\\/]+" if os.name == "nt" else r"/+"
    if any(part in (".", "..") for part in re.split(separators, value)):
        raise ValueError(f"DESTDIR contains dot segments: {value}")
    path = Path(value)
    if not path.is_absolute():
        raise ValueError(f"DESTDIR must be an absolute path: {value}")
    normalized = Path(os.path.normpath(value))
    if normalized == normalized.parent:
        raise ValueError("DESTDIR must not be the filesystem root")
    return normalized


def check_ancestors(path: Path) -> None:
    """Reject linked or non-directory ancestors before creating anything."""
    current = path.parent
    while True:
        if is_link(current):
            raise ValueError(
                f"DESTDIR ancestor must not be a symlink or junction: {current}"
            )
        if current.exists() and not current.is_dir():
            raise ValueError(f"DESTDIR ancestor is not a directory: {current}")
        parent = current.parent
        if parent == current:
            return
        current = parent


def validate_stage_root(value: str) -> Path:
    """Validate one DESTDIR for package.sh stage."""
    path = normalize_stage_root(value)
    if is_link(path):
        raise ValueError("DESTDIR must not be a symlink or junction")
    check_ancestors(path)
    if path.exists() and not path.is_dir():
        raise ValueError(f"DESTDIR must be a directory: {path}")
    return path


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) > 1:
        print("ERROR: expected at most one DESTDIR argument", file=sys.stderr)
        return 1
    value = args[0] if args else ""
    try:
        validate_stage_root(value)
    except (OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
