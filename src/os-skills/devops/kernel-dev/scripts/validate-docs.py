#!/usr/bin/env python3
"""Validate kernel-dev reference commands against known bad patterns."""

import os
import stat
import sys
from pathlib import Path
from typing import List, Tuple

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


def _reason(exc: OSError) -> str:
    return exc.strerror or type(exc).__name__


def _check_entry(path: Path, *, directory: bool) -> List[str]:
    label = "docs directory" if directory else path.name
    # One non-following lookup preserves the difference between ENOENT
    # and failures that pathlib predicates can turn into False.
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return ["docs directory: missing" if directory else f"{label}: missing file"]
    except OSError as exc:
        return [f"{label}: cannot inspect: {_reason(exc)}"]

    if stat.S_ISLNK(mode):
        return [f"{label}: symlink not allowed"]
    if directory:
        if not stat.S_ISDIR(mode):
            return ["docs directory: not a directory"]
    elif not stat.S_ISREG(mode):
        return [f"{label}: not a regular file"]
    return []


def check_file(
    path: Path, forbidden: Tuple[str, ...], required: Tuple[str, ...]
) -> List[str]:
    errors = _check_entry(path, directory=False)
    if errors:
        return errors
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return [f"{path.name}: cannot read file: invalid UTF-8"]
    except OSError as exc:
        return [f"{path.name}: cannot read file: {_reason(exc)}"]
    for pattern in forbidden:
        if pattern in text:
            errors.append(f"{path.name}: forbidden pattern {pattern!r}")
    for pattern in required:
        if pattern not in text:
            errors.append(f"{path.name}: missing required pattern {pattern!r}")
    return errors


def check_docs_dir(docs_dir: Path) -> List[str]:
    errors = _check_entry(docs_dir, directory=True)
    if errors:
        return errors
    # Looking up "." requires search permission without requiring a listing.
    # Path would normalize the trailing dot away before the system call.
    try:
        os.stat(os.path.join(str(docs_dir), os.curdir))
    except OSError as exc:
        return [f"docs directory: cannot search: {_reason(exc)}"]
    return []


def check_document(docs_dir: Path, name: str, forbidden: Tuple[str, ...]) -> List[str]:
    return check_file(docs_dir / name, forbidden, REQUIRED.get(name, ()))


def validate(docs_dir: Path = DOCS_DIR) -> List[str]:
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
