#!/usr/bin/env python3
"""Update or verify the checked-in COSH Skill lists against the release catalog."""

import argparse
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

from release_catalog import read_catalog


def _write_text_atomic(path: Path, content: str) -> None:
    """Atomically replace *path* with *content* while preserving mode bits."""
    keep_mode = stat.S_IMODE(path.stat().st_mode)
    fd = None
    staging = None
    try:
        fd, staging = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = None
            handle.write(content)
            handle.flush()
            if hasattr(os, "fchmod"):
                try:
                    os.fchmod(handle.fileno(), keep_mode)
                except OSError:
                    pass
            os.fsync(handle.fileno())
        if not hasattr(os, "fchmod"):
            try:
                os.chmod(staging, keep_mode)
            except OSError:
                pass
        os.replace(staging, str(path))
        staging = None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if staging is not None:
            try:
                os.unlink(staging)
            except OSError:
                pass


def _validate_regular_manifest(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"COSH manifest must not be a symlink: {path}")
    if not path.is_file():
        raise ValueError(f"COSH manifest is not a regular file: {path}")


def sync_manifests(source: Path, *, write: bool) -> List[Path]:
    """Return manifests whose Skill lists differ from the release catalog."""
    released = read_catalog(source)
    categories = {path.parent for path in released}

    for entry in sorted(source.iterdir()):
        if entry.is_symlink():
            if entry.is_dir():
                candidate = entry / "cosh-extension.json"
                if candidate.is_symlink() or candidate.exists():
                    raise ValueError(
                        f"COSH category directory must not be a symlink: {entry}"
                    )
            continue
        if not entry.is_dir():
            continue
        candidate = entry / "cosh-extension.json"
        if candidate.is_symlink():
            raise ValueError(f"COSH manifest must not be a symlink: {candidate}")
        if candidate.exists():
            if not candidate.is_file():
                raise ValueError(f"COSH manifest is not a regular file: {candidate}")
            categories.add(entry.relative_to(source))

    expected = {Path("."): [path.as_posix() for path in released]}
    for category in sorted(categories):
        expected[category] = [path.name for path in released if path.parent == category]

    changed: List[Path] = []
    pending_writes: List[Tuple[Path, Dict[str, Any]]] = []
    for directory, skills in expected.items():
        directory_path = source / directory
        if directory != Path(".") and directory_path.is_symlink():
            raise ValueError(
                f"COSH category directory must not be a symlink: {directory_path}"
            )
        path = directory_path / "cosh-extension.json"
        _validate_regular_manifest(path)
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError(f"COSH manifest must be a JSON object: {path}")
        if manifest.get("skills") != skills:
            changed.append(path)
            if write:
                updated = dict(manifest)
                updated["skills"] = skills
                pending_writes.append((path, updated))

    for path, updated in pending_writes:
        _write_text_atomic(
            path,
            json.dumps(updated, ensure_ascii=False, indent=2) + "\n",
        )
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
