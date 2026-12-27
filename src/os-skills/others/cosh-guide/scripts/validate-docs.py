#!/usr/bin/env python3
"""Validate cosh-guide reference paths against known typos."""

from __future__ import annotations

import sys
from pathlib import Path

REFERENCE_DIR = Path(__file__).resolve().parent.parent / "reference"
FORBIDDEN = ("coplit-shell",)
REQUIRED = {
    "features.md": ("~/.copilot-shell/locales/es.js",),
}


def check_file(path: Path, forbidden: tuple[str, ...], required: tuple[str, ...]) -> list[str]:
    text = path.read_text(encoding="utf-8")
    errors = []
    for pattern in forbidden:
        if pattern in text:
            errors.append(f"{path.name}: forbidden pattern {pattern!r}")
    for pattern in required:
        if pattern not in text:
            errors.append(f"{path.name}: missing required pattern {pattern!r}")
    return errors


def validate(reference_dir: Path = REFERENCE_DIR) -> list[str]:
    files = sorted(reference_dir.glob("*.md"))
    if not files:
        return ["no reference markdown files found"]
    errors = []
    for path in files:
        errors.extend(check_file(path, FORBIDDEN, REQUIRED.get(path.name, ())))
    return errors


def main() -> int:
    errors = validate()
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("cosh-guide references OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
