#!/usr/bin/env python3
"""Validate only this component's destination paths before copying files."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

_JUNCTION_REPARSE_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _link_kind(path: Path) -> str | None:
    """Return 'symlink' or 'junction' when *path* is a link, else None."""
    if path.is_symlink():
        return "symlink"
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None:
        try:
            if is_junction():
                return "junction"
        except OSError:
            return None
        return None
    if os.name == "nt":
        try:
            if os.lstat(path).st_reparse_tag == _JUNCTION_REPARSE_TAG:
                return "junction"
        except OSError:
            return None
    return None


def _check_tree(root: Path) -> None:
    """Walk an existing tree fail-closed without swallowing directory errors."""
    stack = [root]
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                child = Path(entry.path)
                link_kind = _link_kind(child)
                if link_kind is not None:
                    raise ValueError(
                        f"installation tree contains a {link_kind}: {child}"
                    )
                child_mode = child.lstat().st_mode
                if stat.S_ISDIR(child_mode):
                    stack.append(child)
                elif not stat.S_ISREG(child_mode):
                    raise ValueError(
                        f"installation tree contains a special file: {child}"
                    )


def check_ancestors(path: Path) -> None:
    """Reject linked ancestors without inspecting unrelated directory contents."""
    for current in (path, *path.parents):
        link_kind = _link_kind(current)
        if link_kind is not None:
            raise ValueError(
                f"installation path must not be a {link_kind}: {current}"
            )
        if current != path and current.exists() and not current.is_dir():
            raise ValueError(f"installation ancestor is not a directory: {current}")


def validate(destination: str, targets: list[str]) -> None:
    """Check an optional temporary root and the exact files or trees written."""
    if destination:
        if (
            "\x00" in destination
            or "\\" in destination
            or not destination.startswith("/")
            or destination.startswith("//")
            or not destination.strip("/")
        ):
            raise ValueError("DESTDIR must be an absolute non-root temporary directory")
        if any(part in (".", "..") for part in destination.split("/")):
            raise ValueError("DESTDIR contains traversal")
        dest_path = Path(destination)
        check_ancestors(dest_path)
        if dest_path.exists() and not dest_path.is_dir():
            raise ValueError(f"DESTDIR is not a directory: {dest_path}")
    dest_prefix = destination.rstrip("/")
    for target in targets:
        kind, sep, raw_path = target.partition(":")
        if (
            not sep
            or kind not in ("file", "tree")
            or not raw_path.startswith("/")
            or raw_path.startswith("//")
            or "\x00" in raw_path
            or "\\" in raw_path
        ):
            raise ValueError(f"invalid installation target: {target}")
        if any(part in (".", "..") for part in raw_path.split("/")):
            raise ValueError(f"installation target contains traversal: {raw_path}")
        if not raw_path.strip("/"):
            raise ValueError("installation target must not be the filesystem root")
        if kind == "file" and raw_path.endswith("/"):
            raise ValueError(f"invalid installation file target: {target}")
        path = Path(dest_prefix + raw_path)
        check_ancestors(path)
        if kind == "file":
            if path.exists() and not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError(f"installation file target is not a file: {path}")
        elif path.exists():
            if not path.is_dir():
                raise ValueError(f"installation tree target is not a directory: {path}")
            _check_tree(path)


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        raise SystemExit("ERROR: usage: check-install.py <destdir> [target ...]")
    try:
        validate(args[0], args[1:])
    except (OSError, ValueError) as error:
        raise SystemExit(f"ERROR: {error}") from error


if __name__ == "__main__":
    main()
