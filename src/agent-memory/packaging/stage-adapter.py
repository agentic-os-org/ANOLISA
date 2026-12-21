#!/usr/bin/env python3
"""Stage the adapter's declared npm runtime files without its build dependencies."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from contextlib import suppress
from pathlib import Path, PurePosixPath, PureWindowsPath


def _is_link_or_junction(path: Path) -> bool:
    """Return True if path is a symlink or a Windows NTFS directory junction."""
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _validate_declared_path(name: object) -> PurePosixPath:
    """Validate one relative payload entry from package.json ``files``."""
    if not isinstance(name, str) or not name.strip() or "\x00" in name or "\\" in name:
        raise ValueError(f"invalid npm runtime path: {name!r}")
    if PureWindowsPath(name).drive:
        raise ValueError(f"invalid npm runtime path: {name}")
    relative = PurePosixPath(name)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError(f"invalid npm runtime path: {name}")
    return relative


def _ensure_no_linked_ancestors(root: Path, relative_parts: tuple[str, ...]) -> None:
    """Reject symlinks/junctions on any component walked from root through relative_parts."""
    current = root
    for part in relative_parts:
        current = current / part
        if _is_link_or_junction(current):
            raise ValueError(f"runtime payload path traverses a symlink: {current}")


def _copy_file_atomically(source_file: Path, target: Path, mode: int) -> None:
    """Stage source_file into a sibling temp file, fsync, chmod, and atomically replace target."""
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with source_file.open("rb") as src:
            dst = os.fdopen(fd, "wb")
            fd = -1
            with dst:
                shutil.copyfileobj(src, dst)
                dst.flush()
                os.fsync(dst.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except BaseException:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def runtime_files(source: Path, dist_dir: Path | None = None) -> dict[Path, Path]:
    """Enumerate the declared plugin payload for staging and raw archives."""
    source = source.resolve()
    package = source / "openclaw"
    if _is_link_or_junction(package):
        raise ValueError(f"runtime payload path traverses a symlink: {package}")
    manifest_path = source / "manifest.json"
    if _is_link_or_junction(manifest_path):
        raise ValueError(f"missing or linked runtime file: {manifest_path}")
    package_json = package / "package.json"
    if _is_link_or_junction(package_json) or not package_json.is_file():
        raise ValueError(f"missing or linked runtime file: {package_json}")
    package_meta = json.loads(package_json.read_text(encoding="utf-8"))
    # Keep ValueError so raw/package.py catches it alongside other manifest errors.
    if not isinstance(package_meta, dict):
        raise ValueError("package.json must contain a JSON object")  # noqa: TRY004
    declared = package_meta.get("files")
    if not isinstance(declared, list):
        raise ValueError("package.json files must be a list of relative paths")  # noqa: TRY004
    if dist_dir is not None and (
        _is_link_or_junction(dist_dir) or not dist_dir.is_dir()
    ):
        raise ValueError(f"invalid or linked dist_dir: {dist_dir}")

    files = {Path("manifest.json"): manifest_path}
    for name in ["package.json", *declared]:
        relative = _validate_declared_path(name)
        if dist_dir is not None and relative.parts[:1] == ("dist",):
            walk_root = dist_dir
            walk_parts = relative.parts[1:]
            path = dist_dir.joinpath(*walk_parts)
        else:
            walk_root = package
            walk_parts = relative.parts
            path = package / relative
        _ensure_no_linked_ancestors(walk_root, walk_parts)
        if _is_link_or_junction(path) or not path.exists():
            raise ValueError(f"missing or linked runtime path: {path}")
        if name.endswith("/") and not path.is_dir():
            raise ValueError(f"runtime directory path is not a directory: {path}")
        if path.is_file():
            candidates = [path]
        elif path.is_dir():
            candidates = list(path.rglob("*"))
        else:
            raise ValueError(f"unsupported runtime path type: {path}")
        for candidate in candidates:
            if _is_link_or_junction(candidate):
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
        if not path.is_file() or _is_link_or_junction(path):
            raise ValueError(f"missing or linked runtime file: {path}")
    return files


def stage(source: Path, destination: Path) -> None:
    source = source.resolve()
    raw_destination = destination.absolute()
    norm_destination = Path(os.path.normpath(os.fspath(raw_destination)))
    for candidate_root in (raw_destination, norm_destination):
        for path in (candidate_root, *candidate_root.parents):
            if _is_link_or_junction(path):
                raise ValueError(f"adapter payload path must not be a symlink: {path}")
    resolved_destination = norm_destination.resolve()
    for candidate_dest in (norm_destination, resolved_destination):
        if (
            candidate_dest == source
            or candidate_dest in source.parents
            or source in candidate_dest.parents
        ):
            raise ValueError("adapter source and destination must not overlap")
    files = runtime_files(source)
    for relative in files:
        target = norm_destination / relative
        for path in (target, *target.parents):
            if _is_link_or_junction(path):
                raise ValueError(f"adapter payload path must not be a symlink: {path}")
        if target.exists() and target.is_dir():
            raise ValueError(f"adapter payload target is a directory: {target}")
        for parent in relative.parents:
            parent_path = norm_destination / parent
            if parent_path.exists() and not parent_path.is_dir():
                raise ValueError(
                    f"adapter payload parent is not a directory: {parent_path}"
                )
    # Without an installation manifest, undeclared files may belong to another
    # installer or an older payload and must not be pruned.
    directories = {norm_destination}
    for relative, source_file in files.items():
        target = norm_destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = 0o755 if source_file.suffix == ".sh" else 0o644
        _copy_file_atomically(source_file, target, mode)
        directories.update(norm_destination / parent for parent in relative.parents)
    for directory in directories:
        directory.chmod(0o755)


def _validate_cli_path(raw: str, label: str) -> Path:
    if not raw or not raw.strip() or "\x00" in raw:
        raise ValueError(f"{label} path must be non-empty and must not contain NUL")
    return Path(raw)


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 2 and args[0] == "--check":
        runtime_files(_validate_cli_path(args[1], "source"))
    elif len(args) == 2 and args[0] != "--check":
        stage(
            _validate_cli_path(args[0], "source"),
            _validate_cli_path(args[1], "destination"),
        )
    else:
        raise ValueError(
            "usage: stage-adapter.py [--check <source> | <source> <destination>]"
        )


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        raise SystemExit(f"ERROR: {error}") from error
