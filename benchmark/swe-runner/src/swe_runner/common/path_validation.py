# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Shared filesystem path validation for runner APIs."""

from __future__ import annotations

import os
import stat
import unicodedata
from pathlib import Path

from swe_runner.common.dataset_registry import _has_available_home


def has_control_chars(value: str) -> bool:
    """Return whether *value* contains any Unicode ``Cc`` control character."""
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def is_link_or_junction(path: Path) -> bool:
    """Return whether *path* is a symbolic link or a Windows NTFS directory junction."""
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return False


_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }
)


def is_windows_reserved_name(value: str) -> bool:
    """Return whether *value* names a Windows device, with or without an extension.

    Windows ignores trailing spaces and dots in a path component before
    resolving device names, so ``CON .txt`` and ``NUL `` are reserved too.
    """
    stem = value.split(".", 1)[0].rstrip(" .")
    return stem.upper() in _WINDOWS_RESERVED_NAMES


def _is_dir_entry(path: Path, st: os.stat_result) -> bool:
    return path.is_dir() if stat.S_ISLNK(st.st_mode) else stat.S_ISDIR(st.st_mode)


def _path_separators() -> tuple[str, ...]:
    return tuple(sep for sep in (os.sep, os.altsep) if sep)


class NonDirectoryPathError(ValueError):
    """A path component that must be a directory is a different kind of entry."""


def _check_existing_ancestors(target: Path, *, raw: str, label: str) -> None:
    for ancestor in target.parents:
        try:
            anc_st = os.lstat(ancestor)
        except FileNotFoundError:
            continue
        except NotADirectoryError as exc:
            raise NonDirectoryPathError(f"{label} has a non-directory ancestor: {raw!r}") from exc
        if not _is_dir_entry(ancestor, anc_st):
            raise NonDirectoryPathError(f"{label} has a non-directory ancestor: {raw!r}") from None
        break


def _is_directory_syntax(raw: str) -> bool:
    seps = _path_separators()
    return (
        raw == "~"
        or raw in {".", ".."}
        or raw.endswith(seps)
        or any(raw.endswith((f"{sep}.", f"{sep}..")) for sep in seps)
    )


def _check_symlink_target(
    target: Path,
    st: os.stat_result,
    *,
    raw: str,
    label: str,
    expect_dir: bool | None,
) -> None:
    if not stat.S_ISLNK(st.st_mode):
        return
    try:
        os.stat(target)
    except FileNotFoundError as exc:
        if expect_dir:
            raise NonDirectoryPathError(f"{label} is a broken symlink: {raw!r}") from exc
        raise ValueError(f"{label} is a broken symlink: {raw!r}") from exc
    except NotADirectoryError as exc:
        raise NonDirectoryPathError(f"{label} has a non-directory ancestor: {raw!r}") from exc
    except OSError:
        return


def resolve_io_path(value: Path | str, *, label: str) -> Path:
    """Validate and expand *value* while preserving literal spaces and ``./~/...``."""
    raw = os.fspath(value)
    if not isinstance(raw, str):
        raise ValueError(f"{label} must be a non-empty path")
    if has_control_chars(raw):
        raise ValueError(f"{label} must not contain control characters: {raw!r}")
    if not raw.strip():
        raise ValueError(f"{label} must be a non-empty path")
    if not raw.startswith("~"):
        path = Path(raw)
        return Path.cwd() / path if str(path).startswith("~") else path
    if not _has_available_home(raw):
        raise ValueError(f"cannot expand home directory in {label} {raw!r}: home directory is unavailable")
    try:
        expanded = Path(raw).expanduser()
    except RuntimeError as exc:
        raise ValueError(f"cannot expand home directory in {label} {raw!r}: {exc}") from exc
    if str(expanded).startswith("~") or has_control_chars(str(expanded)):
        raise ValueError(f"cannot expand home directory in {label} {raw!r}: invalid home directory")
    return expanded


def _resolve_target_path(value: Path | str, *, label: str, expect_dir: bool) -> Path:
    target = resolve_io_path(value, label=label)
    raw = os.fspath(value)
    if not expect_dir and _is_directory_syntax(raw):
        raise ValueError(f"{label} must be a file path, not a directory path: {raw!r}")
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        _check_existing_ancestors(target, raw=raw, label=label)
        return target
    except NotADirectoryError as exc:
        raise NonDirectoryPathError(f"{label} has a non-directory ancestor: {raw!r}") from exc
    _check_symlink_target(target, st, raw=raw, label=label, expect_dir=expect_dir)
    if expect_dir and not _is_dir_entry(target, st):
        raise NonDirectoryPathError(f"{label} must be a directory: {raw!r}")
    if not expect_dir and target.is_dir():
        raise ValueError(f"{label} must be a file path, not a directory: {raw!r}")
    return target


def resolve_directory_path(value: Path | str, *, label: str) -> Path:
    """Validate *value* as a directory path before creating or reading files."""
    return _resolve_target_path(value, label=label, expect_dir=True)


def resolve_replaceable_directory_path(value: Path | str, *, label: str) -> Path:
    """Validate *value* as a directory path whose target entry itself may be replaced."""
    target = resolve_io_path(value, label=label)
    raw = os.fspath(value)
    if target == target.parent:
        raise ValueError(f"{label} must not be a root or current directory: {raw!r}")
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        _check_existing_ancestors(target, raw=raw, label=label)
        return target
    except NotADirectoryError as exc:
        raise ValueError(f"{label} has a non-directory ancestor: {raw!r}") from exc
    _check_symlink_target(target, st, raw=raw, label=label, expect_dir=None)
    if raw.endswith(_path_separators()) and not _is_dir_entry(target, st):
        raise ValueError(f"{label} must be a directory: {raw!r}")
    return target


def resolve_file_path(value: Path | str, *, label: str) -> Path:
    """Validate *value* as a file path before opening or probing disk."""
    return _resolve_target_path(value, label=label, expect_dir=False)


def resolve_filesystem_path(value: Path | str, *, label: str) -> Path:
    """Validate *value* as a file or directory path before probing disk."""
    target = resolve_io_path(value, label=label)
    raw = os.fspath(value)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        _check_existing_ancestors(target, raw=raw, label=label)
        return target
    except NotADirectoryError as exc:
        raise ValueError(f"{label} has a non-directory ancestor: {raw!r}") from exc
    _check_symlink_target(target, st, raw=raw, label=label, expect_dir=None)
    if raw.endswith(_path_separators()) and not _is_dir_entry(target, st):
        raise ValueError(f"{label} must be a directory: {raw!r}")
    return target
