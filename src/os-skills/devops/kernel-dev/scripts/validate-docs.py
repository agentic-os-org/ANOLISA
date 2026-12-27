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


def validate(docs_dir: Path = DOCS_DIR) -> list[str]:
    errors = []
    for name, forbidden in FORBIDDEN.items():
        path = docs_dir / name
        if not path.is_file():
            errors.append(f"{name}: missing file")
            continue
        errors.extend(check_file(path, forbidden, REQUIRED.get(name, ())))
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
