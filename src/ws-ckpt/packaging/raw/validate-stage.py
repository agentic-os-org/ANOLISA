#!/usr/bin/env python3
"""Validate the raw package staging root before writing payload files."""

from __future__ import annotations

import sys
from pathlib import Path


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def validate(stage_text: str) -> None:
    if not stage_text:
        raise ValueError("DESTDIR is required by stage")
    if (
        "\x00" in stage_text
        or "\\" in stage_text
        or not stage_text.startswith("/")
        or stage_text.startswith("//")
    ):
        raise ValueError(f"DESTDIR must be an absolute path without dot segments: {stage_text}")
    if not stage_text.strip("/"):
        raise ValueError("DESTDIR must not be the filesystem root")
    parts = stage_text.split("/")
    if any(part in (".", "..") for part in parts):
        raise ValueError(f"DESTDIR must not contain dot segments: {stage_text}")
    path = Path(stage_text)
    for current in (path, *path.parents):
        if _is_link(current):
            raise ValueError(f"DESTDIR must not be a symlink or junction: {current}")
        if current != path and current.exists() and not current.is_dir():
            raise ValueError(f"DESTDIR ancestor is not a directory: {current}")
    if path.exists() and not path.is_dir():
        raise ValueError(f"DESTDIR must be a directory: {path}")


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        raise SystemExit("ERROR: usage: validate-stage.py <DESTDIR>")
    try:
        validate(args[0])
    except (OSError, ValueError) as error:
        raise SystemExit(f"ERROR: {error}") from error


if __name__ == "__main__":
    main()
