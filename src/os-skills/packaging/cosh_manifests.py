#!/usr/bin/env python3
"""Update or verify the checked-in COSH Skill lists against the release catalog."""

import argparse
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import List

from release_catalog import read_catalog


def _write_text_atomic(path: Path, text: str) -> None:
    """Write UTF-8 text atomically using a temp file in the target directory."""
    mode = 0o644
    try:
        st = path.lstat()
        if stat.S_ISREG(st.st_mode):
            mode = stat.S_IMODE(st.st_mode)
    except OSError:
        pass
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    closed = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            closed = True
            handle.write(text)
        os.chmod(temp_name, mode)
        os.replace(temp_name, str(path))
    except BaseException:
        if not closed:
            os.close(fd)
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def sync_manifests(source: Path, *, write: bool) -> List[Path]:
    """Return manifests whose Skill lists differ from the release catalog."""
    released = read_catalog(source)
    categories = {path.parent for path in released}
    for entry in sorted(source.iterdir()):
        manifest_path = entry / "cosh-extension.json"
        if entry.is_symlink():
            if entry.is_dir() and (
                manifest_path.exists() or manifest_path.is_symlink()
            ):
                raise ValueError(
                    f"COSH manifest category must not be a symlink: {entry.name}"
                )
            continue
        if entry.is_dir() and (manifest_path.exists() or manifest_path.is_symlink()):
            categories.add(entry.relative_to(source))
    expected = {Path("."): [path.as_posix() for path in released]}
    for category in sorted(categories):
        expected[category] = [path.name for path in released if path.parent == category]

    changed = []
    updates = []
    for directory, skills in expected.items():
        category_dir = source / directory
        if directory != Path(".") and category_dir.is_symlink():
            raise ValueError(
                f"COSH manifest category must not be a symlink: {directory.as_posix()}"
            )
        path = category_dir / "cosh-extension.json"
        if path.is_symlink():
            raise ValueError(
                f"COSH manifest must not be a symlink: {path.relative_to(source).as_posix()}"
            )
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError(
                f"COSH manifest must be a JSON object: {path.relative_to(source).as_posix()}"
            )
        if manifest.get("skills") != skills:
            changed.append(path)
            if write:
                manifest["skills"] = skills
                updates.append(
                    (path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
                )
    for path, content in updates:
        _write_text_atomic(path, content)
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write", action="store_true", help="Update each manifest's Skill list."
    )
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1]
    try:
        changed = sync_manifests(source, write=args.write)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    if changed and not args.write:
        print(
            "COSH manifests differ from packaging/released-skills.txt. Run this script with --write."
        )
        for path in changed:
            print(path.relative_to(source))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
