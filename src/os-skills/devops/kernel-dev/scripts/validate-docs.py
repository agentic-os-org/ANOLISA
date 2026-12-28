#!/usr/bin/env python3
"""Validate kernel-dev reference commands against known bad patterns."""

from __future__ import annotations

import sys
from pathlib import Path

DOCS_DIR = Path(__file__).resolve().parent.parent / "docs"

FORBIDDEN = {
    "troubleshooting.md": ("install * /bin/true",),
    "module-signing.md": ("sudo scripts/sign-file",),
    "build-performance.md": ("ccache --clean", "make CC=distcc gcc"),
}

REQUIRED = {
    "troubleshooting.md": ("mokutil --disable-validation",),
    "module-signing.md": ("Change Secure Boot state", "scripts/sign-file"),
    "build-performance.md": (
        "ccache --clear",
        "mkdir -p ~/.distcc",
        'CC="distcc gcc"',
    ),
}


def check_file(path: Path, forbidden: tuple[str, ...], required: tuple[str, ...]) -> list[str]:
    if path.is_symlink():
        return [f"{path.name}: symlink not allowed"]
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return [f"{path.name}: cannot read file: invalid UTF-8"]
    except OSError as exc:
        return [f"{path.name}: cannot read file: {exc.strerror or type(exc).__name__}"]
    errors = []
    for pattern in forbidden:
        if pattern in text:
            errors.append(f"{path.name}: forbidden pattern {pattern!r}")
    for pattern in required:
        if pattern not in text:
            errors.append(f"{path.name}: missing required pattern {pattern!r}")
    return errors


def check_docs_dir(docs_dir: Path) -> list[str]:
    if docs_dir.is_symlink():
        return ["docs directory: symlink not allowed"]
    if not docs_dir.exists():
        return ["docs directory: missing"]
    if not docs_dir.is_dir():
        return ["docs directory: not a directory"]
    return []


def check_document(docs_dir: Path, name: str, forbidden: tuple[str, ...]) -> list[str]:
    path = docs_dir / name
    if path.is_symlink():
        return [f"{name}: symlink not allowed"]
    if not path.exists():
        return [f"{name}: missing file"]
    if not path.is_file():
        return [f"{name}: not a regular file"]
    return check_file(path, forbidden, REQUIRED.get(name, ()))


def validate(docs_dir: Path = DOCS_DIR) -> list[str]:
    errors = check_docs_dir(docs_dir)
    if errors:
        return errors
    for name, forbidden in FORBIDDEN.items():
        errors.extend(check_document(docs_dir, name, forbidden))
    return errors


def main() -> int:
    errors = validate()
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("kernel-dev docs commands OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
