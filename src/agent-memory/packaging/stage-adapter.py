#!/usr/bin/env python3
"""Stage the adapter's declared npm runtime files without its build dependencies."""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path, PurePosixPath, PureWindowsPath


def check_path(path: Path, *, directory: bool | None, allow_missing: bool = False) -> bool:
    """Reject links and special nodes from the root down. Return whether the leaf is a directory."""
    for entry in (*reversed(path.parents), path):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            if allow_missing:
                continue
            raise ValueError(f"missing runtime path: {entry}") from None
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError(f"adapter path must not be a symlink or junction: {entry}")
        if entry != path or directory is True:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"expected directory: {entry}")
        elif directory is None and stat.S_ISDIR(info.st_mode):
            return True
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError(f"expected regular file: {entry}")
    return bool(directory)


def runtime_files(source: Path, dist_dir: Path | None = None) -> dict[Path, Path]:
    """Enumerate the declared plugin payload for staging and raw archives."""
    package = source / "openclaw"
    metadata = package / "package.json"
    check_path(source / "manifest.json", directory=False)
    check_path(metadata, directory=False)
    if dist_dir is not None:
        check_path(dist_dir, directory=True)
    try:
        data = json.loads(metadata.read_text(encoding="utf-8"))
    except RecursionError as error:
        raise ValueError("package.json nesting too deep") from error
    declared = data.get("files") if isinstance(data, dict) else None
    if not isinstance(declared, list) or not all(isinstance(name, str) for name in declared):
        raise ValueError("package.json files must be a list of strings")
    files = {Path("manifest.json"): source / "manifest.json"}
    for name in ["package.json", *declared]:
        relative = PurePosixPath(name)
        if (
            not name.strip() or not relative.parts or relative.is_absolute()
            or ".." in relative.parts or "\0" in name or "\\" in name
            or PureWindowsPath(name).drive
        ):
            raise ValueError(f"invalid npm runtime path: {name}")
        path = package / relative
        if dist_dir is not None and relative.parts[:1] == ("dist",):
            path = dist_dir.joinpath(*relative.parts[1:])
        pending = [(path, Path("openclaw") / relative)]
        while pending:
            candidate, target = pending.pop()
            if check_path(candidate, directory=None):
                pending.extend((child, target / child.name) for child in candidate.iterdir())
            else:
                if candidate == path and name.endswith("/"):
                    raise ValueError(f"expected directory: {name}")
                if target != Path("openclaw/dist/build-meta.json"):
                    files[target] = candidate
    if Path("openclaw/dist/index.js") not in files:
        raise ValueError("adapter runtime is missing dist/index.js")
    return files


def _directory_mode(directory: Path) -> int | None:
    """Return the mode of an existing staging directory, or None when missing."""
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"expected directory: {directory}")
    return stat.S_IMODE(info.st_mode)


def _staging_directories(destination: Path, files: dict[Path, Path]) -> dict[Path, int | None]:
    """Map every directory touched by staging to its pre-existing mode."""
    directories = {destination}
    for relative in files:
        directories.update(destination / parent for parent in relative.parents)
    return {directory: _directory_mode(directory) for directory in directories}


def stage(source: Path, destination: Path) -> None:
    check_path(source, directory=True)
    check_path(destination, directory=True, allow_missing=True)
    source = source.resolve()
    destination = destination.resolve()
    if destination == source or destination in source.parents or source in destination.parents:
        raise ValueError("adapter source and destination must not overlap")
    files = runtime_files(source)
    for relative in files:
        check_path(destination / relative, directory=False, allow_missing=True)
    # Without an installation manifest, undeclared files may belong to another
    # installer or an older payload and must not be pruned.
    directories = _staging_directories(destination, files)
    for relative, source_file in files.items():
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as output, source_file.open("rb") as stream:
                shutil.copyfileobj(stream, output)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temporary, 0o755 if source_file.suffix == ".sh" else 0o644)
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
    for directory, mode in directories.items():
        if mode is None:
            directory.chmod(0o755)


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--check":
            runtime_files(Path(sys.argv[2]))
        elif len(sys.argv) == 3 and not sys.argv[1].startswith("-"):
            stage(Path(sys.argv[1]), Path(sys.argv[2]))
        else:
            raise ValueError("usage: stage-adapter.py SOURCE DESTINATION | --check SOURCE")
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(f"ERROR: {error}") from error
