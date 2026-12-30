#!/usr/bin/env python3
"""Check the cosh-guide reference files and their path examples."""

from __future__ import annotations

import argparse
import re
import os
import stat
import sys
from pathlib import Path

REFERENCE_DIR = Path(__file__).resolve().parent.parent / "reference"
FORBIDDEN = ("coplit-shell",)
# Every guide in the skill index must exist, even without a required example.
REQUIRED = {
    "commands.md": (),
    "configuration.md": (),
    "features.md": ("~/.copilot-shell/locales/es.js",),
}

# A required example only counts as present when the path ends at a token
# boundary. Otherwise a sibling name such as `es.json` or `es.js.bak` would
# satisfy the check even though the reference documents a different file. A
# plain sentence-ending period still terminates the path.
PATH_CHARACTERS = r"A-Za-z0-9_~/\-\\"
_JUNCTION_REPARSE_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _is_link_or_junction(path: Path) -> bool:
    """Return True if path is a symlink or a Windows NTFS directory junction."""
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
            return getattr(os.lstat(path), "st_reparse_tag", 0) == _JUNCTION_REPARSE_TAG
        except OSError:
            return False
    return False


def _inspect_reference_dir(reference_dir: Path) -> tuple[list[Path], list[str]]:
    """Return sorted Markdown entries and any directory-level errors."""
    try:
        if _is_link_or_junction(reference_dir):
            return [], ["reference directory: symlink or junction not allowed"]
        if not reference_dir.is_dir():
            return [], ["reference directory: not a directory"]
        files = sorted(p for p in reference_dir.iterdir() if p.match("*.md"))
    except OSError as exc:
        return [], [f"cannot list reference directory: {exc}"]
    if not files:
        return [], ["no reference markdown files found"]
    return files, []


def required_path_pattern(example: str) -> re.Pattern[str]:
    continuation = rf"[{PATH_CHARACTERS}]|\.[{PATH_CHARACTERS}]"
    return re.compile(re.escape(example) + rf"(?!{continuation})")


def has_required_path(text: str, example: str) -> bool:
    return required_path_pattern(example).search(text) is not None


def check_file(path: Path, forbidden: tuple[str, ...], required: tuple[str, ...]) -> list[str]:
    try:
        if _is_link_or_junction(path):
            return [f"{path.name}: symlink or junction not allowed"]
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
    files, errors = _inspect_reference_dir(reference_dir)
    if errors:
        return errors
    missing = REQUIRED.keys() - {path.name for path in files}
    errors = [f"missing required file: {name}" for name in sorted(missing)]
    for path in files:
        errors.extend(check_file(path, FORBIDDEN, REQUIRED.get(path.name, ())))
    return errors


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


def _parse_args(argv: list[str] | None) -> None:
    """Parse command-line options and reject unknown arguments early."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        allow_abbrev=False,
    )
    parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _parse_args([] if argv is None else argv)
    errors = validate()
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    try:
        print("cosh-guide references OK", flush=True)
    except OSError as error:
        return _report_stdout_failure("cosh-guide validation result", error)
    return 0


def _run_cli(argv: list[str]) -> int:
    """Run main() and report closed or failed stdout writes with status 1."""
    try:
        code = main(argv)
    except OSError as error:
        return _report_stdout_failure("cosh-guide validation result", error)
    except SystemExit as error:
        if error.code not in (None, 0):
            raise
        code = 0
    if code != 0:
        return code
    if sys.stdout is not None:
        try:
            sys.stdout.flush()
        except OSError as error:
            return _report_stdout_failure("cosh-guide validation result", error)
    return code


if __name__ == "__main__":
    raise SystemExit(_run_cli(sys.argv[1:]))
