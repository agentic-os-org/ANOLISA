#!/usr/bin/env python3
"""Validate cosh-guide reference paths against known typos."""

from __future__ import annotations

import re
import sys
from pathlib import Path

REFERENCE_DIR = Path(__file__).resolve().parent.parent / "reference"
FORBIDDEN = ("coplit-shell",)
REQUIRED = {
    "features.md": ("~/.copilot-shell/locales/es.js",),
}

# A required example only counts as present when the path ends at a token
# boundary. Otherwise a sibling name such as `es.json` or `es.js.bak` would
# satisfy the check even though the reference documents a different file. A
# plain sentence-ending period still terminates the path.
PATH_CHARACTERS = r"A-Za-z0-9_~/\-\\"


def required_path_pattern(example: str) -> re.Pattern[str]:
    continuation = rf"[{PATH_CHARACTERS}]|\.[{PATH_CHARACTERS}]"
    return re.compile(re.escape(example) + rf"(?!{continuation})")


def has_required_path(text: str, example: str) -> bool:
    return required_path_pattern(example).search(text) is not None


def check_file(path: Path, forbidden: tuple[str, ...], required: tuple[str, ...]) -> list[str]:
    try:
        if path.is_symlink():
            return [f"{path.name}: symlink not allowed"]
        if not path.is_file():
            return [f"{path.name}: not a regular file"]
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"{path.name}: cannot read UTF-8 reference: {exc}"]

    errors = []
    for pattern in forbidden:
        if pattern in text:
            errors.append(f"{path.name}: forbidden pattern {pattern!r}")
    for pattern in required:
        if not has_required_path(text, pattern):
            errors.append(f"{path.name}: missing required pattern {pattern!r}")
    return errors


def validate(reference_dir: Path = REFERENCE_DIR) -> list[str]:
    try:
        if reference_dir.is_symlink():
            return ["reference directory: symlink not allowed"]
        files = sorted(p for p in reference_dir.iterdir() if p.match("*.md"))
    except OSError as exc:
        return [f"cannot list reference directory: {exc}"]

    if not files:
        return ["no reference markdown files found"]
    missing = REQUIRED.keys() - {path.name for path in files}
    errors = [f"missing required file: {name}" for name in sorted(missing)]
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
