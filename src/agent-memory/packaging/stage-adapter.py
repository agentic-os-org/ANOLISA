#!/usr/bin/env python3
"""Stage the adapter's declared npm runtime files without its build dependencies."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path, PurePosixPath


def _check_no_symlinks_under(base: Path, relative: PurePosixPath) -> Path:
    current = base
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"missing or linked runtime path: {current}")
    return current


def _copy_file_atomic(source_file: Path, target: Path, mode: int) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        os.close(fd)
        shutil.copyfile(source_file, tmp_path)
        tmp_path.chmod(mode)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def runtime_files(source: Path, dist_dir: Path | None = None) -> dict[Path, Path]:
    """Enumerate the declared plugin payload for staging and raw archives."""
    source = source.resolve()
    package = source / "openclaw"
    if package.is_symlink() or not package.is_dir():
        raise ValueError(f"adapter package directory must not be a symlink: {package}")
    pkg_json = package / "package.json"
    if pkg_json.is_symlink() or not pkg_json.is_file():
        raise ValueError(f"missing or linked runtime path: {pkg_json}")
    package_doc = json.loads(pkg_json.read_text(encoding="utf-8"))
    if not isinstance(package_doc, dict):
        raise ValueError(f"package.json must be a JSON object: {pkg_json}")
    declared = package_doc["files"]
    if not isinstance(declared, list) or not all(
        isinstance(item, str) and item for item in declared
    ):
        raise ValueError(f"package.json files must be a list of non-empty strings: {pkg_json}")
    files = {Path("manifest.json"): source / "manifest.json"}
    for name in ["package.json", *declared]:
        relative = PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError(f"invalid npm runtime path: {name}")
        if dist_dir is not None and relative.parts[:1] == ("dist",):
            if dist_dir.is_symlink() or not dist_dir.is_dir():
                raise ValueError(f"missing or linked runtime path: {dist_dir}")
            path = _check_no_symlinks_under(dist_dir, PurePosixPath(*relative.parts[1:]))
        else:
            path = _check_no_symlinks_under(package, relative)
        if path.is_symlink() or not path.exists():
            raise ValueError(f"missing or linked runtime path: {path}")
        if path.is_file():
            candidates = [path]
        elif path.is_dir():
            candidates = []
            for root_dir, dirnames, filenames in os.walk(path, followlinks=False):
                root_path = Path(root_dir)
                for dirname in dirnames:
                    child_dir = root_path / dirname
                    if child_dir.is_symlink():
                        raise ValueError(f"runtime payload contains a symlink: {child_dir}")
                for filename in filenames:
                    candidates.append(root_path / filename)
        else:
            raise ValueError(f"unsupported runtime path type: {path}")
        for candidate in candidates:
            if candidate.is_symlink():
                raise ValueError(f"runtime payload contains a symlink: {candidate}")
            if candidate.is_file():
                target = Path("openclaw") / relative
                if path.is_dir():
                    target /= candidate.relative_to(path)
                if target != Path("openclaw/dist/build-meta.json"):
                    files[target] = candidate
    if Path("openclaw/dist/index.js") not in files:
        raise ValueError("adapter runtime is missing dist/index.js")
    for path in files.values():
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"missing or linked runtime file: {path}")
    return files


def stage(source: Path, destination: Path) -> None:
    source = source.resolve()
    destination = Path(os.path.normpath(os.path.abspath(destination)))
    for ancestor in (destination, *destination.parents):
        if ancestor.is_symlink():
            raise ValueError(f"adapter payload path must not be a symlink: {ancestor}")
    if destination == source or destination in source.parents or source in destination.parents:
        raise ValueError("adapter source and destination must not overlap")
    files = runtime_files(source)
    for relative in files:
        target = destination / relative
        for path in (target, *target.parents):
            if path.is_symlink():
                raise ValueError(f"adapter payload path must not be a symlink: {path}")
    # Without an installation manifest, undeclared files may belong to another
    # installer or an older payload and must not be pruned.
    directories = {destination}
    for relative, source_file in files.items():
        target = destination / relative
        mode = 0o755 if source_file.suffix == ".sh" else 0o644
        _copy_file_atomic(source_file, target, mode)
        directories.update(destination / parent for parent in relative.parents)
    for directory in directories:
        directory.chmod(0o755)


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--check":
            runtime_files(Path(sys.argv[2]))
        elif len(sys.argv) == 3:
            stage(Path(sys.argv[1]), Path(sys.argv[2]))
        else:
            raise ValueError("expected [--check] <source> [destination] arguments")
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(f"ERROR: {error}") from error
