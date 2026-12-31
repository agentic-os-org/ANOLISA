#!/usr/bin/env python3
"""Validate kernel-dev reference commands against known bad patterns."""

from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path

DOCS_DIR = Path(__file__).resolve().parent.parent / "docs"

FORBIDDEN = {
    "troubleshooting.md": ("install * /bin/true",),
    "module-signing.md": ("sudo scripts/sign-file", "mokutil --clear-mok"),
    "build-performance.md": ("ccache --clean", "make CC=distcc gcc", "CONFIG_PREEMPT=y"),
}

REQUIRED = {
    "troubleshooting.md": ("mokutil --disable-validation",),
    "module-signing.md": (
        "Change Secure Boot state",
        "scripts/sign-file",
        "mokutil --revoke-import",
    ),
    "build-performance.md": (
        "ccache --clear",
        "mkdir -p ~/.distcc",
        'CC="distcc gcc"',
    ),
}


_JUNCTION_REPARSE_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def describe_os_error(exc: OSError) -> str:
    return exc.strerror or type(exc).__name__


def _is_junction(path: Path, st=None) -> bool:
    """Return True if path is a Windows NTFS directory junction."""
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None:
        try:
            if is_junction():
                return True
        except OSError:
            pass
    if os.name != "nt":
        return False
    if st is None:
        try:
            st = os.lstat(path)
        except OSError:
            return False
    return getattr(st, "st_reparse_tag", 0) == _JUNCTION_REPARSE_TAG


def check_file(path: Path, forbidden: tuple[str, ...], required: tuple[str, ...]) -> list[str]:
    try:
        if path.is_symlink() or _is_junction(path):
            return [f"{path.name}: symlink not allowed"]
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return [f"{path.name}: cannot read file: invalid UTF-8"]
    except OSError as exc:
        return [f"{path.name}: cannot read file: {describe_os_error(exc)}"]
    errors = []
    for pattern in forbidden:
        if pattern in text:
            errors.append(f"{path.name}: forbidden pattern {pattern!r}")
    for pattern in required:
        if pattern not in text:
            errors.append(f"{path.name}: missing required pattern {pattern!r}")
    return errors


def check_docs_dir(docs_dir: Path) -> list[str]:
    try:
        st = docs_dir.lstat()
    except FileNotFoundError:
        return ["docs directory: missing"]
    except OSError as exc:
        return [f"docs directory: cannot access directory: {describe_os_error(exc)}"]
    if stat.S_ISLNK(st.st_mode) or _is_junction(docs_dir, st):
        return ["docs directory: symlink not allowed"]
    if not stat.S_ISDIR(st.st_mode):
        return ["docs directory: not a directory"]
    if not os.access(docs_dir, os.R_OK | os.X_OK):
        return ["docs directory: not readable"]
    return []


def check_document(docs_dir: Path, name: str, forbidden: tuple[str, ...]) -> list[str]:
    path = docs_dir / name
    try:
        st = path.lstat()
    except FileNotFoundError:
        return [f"{name}: missing file"]
    except OSError as exc:
        return [f"{name}: cannot access file: {describe_os_error(exc)}"]
    if stat.S_ISLNK(st.st_mode) or _is_junction(path, st):
        return [f"{name}: symlink not allowed"]
    if not stat.S_ISREG(st.st_mode):
        return [f"{name}: not a regular file"]
    return check_file(path, forbidden, REQUIRED.get(name, ()))


def validate(docs_dir: Path = DOCS_DIR) -> list[str]:
    errors = check_docs_dir(docs_dir)
    if errors:
        return errors
    for name, forbidden in FORBIDDEN.items():
        errors.extend(check_document(docs_dir, name, forbidden))
    return errors


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description=__doc__).parse_args([] if argv is None else argv)
    errors = validate()
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("kernel-dev docs commands OK")
    return 0


def _report_stdout_failure(what: str, error: OSError) -> int:
    """Report a failed stdout write and keep shutdown from raising again."""
    sys.stderr.write("error: cannot write %s: %s\n" % (what, error))
    # Python flushes sys.stdout at shutdown; point it at devnull so a closed
    # pipe cannot raise again and change the exit status. When fd 1 is already
    # closed, os.open() returns fd 1 itself, so keep it open as devnull.
    try:
        target = sys.stdout.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        if devnull != target:
            try:
                os.dup2(devnull, target)
            finally:
                os.close(devnull)
    except (AttributeError, OSError, ValueError):
        pass
    return 1


def _run_cli(argv: list[str] | None = None) -> int:
    """Run main() and report closed or failed stdout writes with status 1."""
    try:
        code = main(argv)
    except OSError as error:
        return _report_stdout_failure("kernel-dev docs validation result", error)
    except SystemExit as error:
        if error.code not in (None, 0):
            raise
        code = 0
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except OSError as error:
            return _report_stdout_failure("kernel-dev docs validation result", error)
    return code


if __name__ == "__main__":
    raise SystemExit(_run_cli(sys.argv[1:]))
