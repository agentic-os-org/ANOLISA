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

"""Shared path validation helpers for standalone task and trial report scripts."""

from __future__ import annotations

import os
import stat
import unicodedata
from pathlib import Path


def _platform_separators() -> tuple[str, ...]:
    return tuple(sep for sep in (os.sep, os.altsep) if sep)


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


def _unsafe_windows_name(name: str) -> bool:
    """Reject a final component Windows would retarget or rewrite."""
    if not name or name in (".", ".."):
        return False
    return name.endswith(".") or name.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES


def has_control_chars(value: str) -> bool:
    """Return True if *value* contains any Unicode Cc control character."""
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _valid_home(value: str) -> bool:
    path = Path(value)
    # Path.is_absolute() can accept a UNC prefix without a server or share.
    if path.drive.startswith("\\\\") and (not path.root or "" in path.drive[2:].split("\\")):
        return False
    return not has_control_chars(value) and path.is_absolute()


def _home_error(label: str, raw: str) -> ValueError:
    return ValueError(f"cannot expand home directory in {label} ({raw!r}): home directory is unavailable")


def has_available_home(raw: str = "~") -> bool:
    """Return True when the home directory referenced by leading ``~`` is usable."""
    if not raw.startswith("~") or has_control_chars(raw):
        return False
    seps = _platform_separators()
    is_current = raw == "~" or any(raw.startswith(f"~{sep}") for sep in seps)
    if not is_current and (os.name == "nt" or raw.startswith("~\\")):
        return False
    if os.name == "nt":
        if "USERPROFILE" in os.environ:
            return _valid_home(os.environ["USERPROFILE"])
        if "HOMEPATH" in os.environ:
            drive = os.environ.get("HOMEDRIVE", "")
            if has_control_chars(drive):
                return False
            return _valid_home(os.path.join(drive, os.environ["HOMEPATH"]))
        return _valid_home(os.environ.get("HOME", ""))
    if is_current and "HOME" in os.environ:
        return _valid_home(os.environ["HOME"])
    try:
        import pwd

        if is_current:
            getuid, getpwuid = getattr(os, "getuid", None), getattr(pwd, "getpwuid", None)
            return callable(getuid) and callable(getpwuid) and _valid_home(getpwuid(getuid()).pw_dir)
        username = raw[1:].partition("/")[0]
        getpwnam = getattr(pwd, "getpwnam", None)
        return callable(getpwnam) and _valid_home(getpwnam(username).pw_dir)
    except (ImportError, KeyError, AttributeError, OSError):
        return False


def expand_script_path(path: str | os.PathLike[str], *, label: str, anchor_relative_tilde: bool = True) -> Path:
    """Validate and expand *path* without trimming literal whitespace."""
    if not isinstance(path, (str, os.PathLike)):
        raise TypeError(f"{label} must be a path, got {type(path).__name__}")
    raw = os.fspath(path)
    if not isinstance(raw, str):
        raise TypeError(f"{label} must be a string path, got {type(raw).__name__}")
    if "\x00" in raw:
        raise ValueError(f"{label} must not contain NUL bytes")
    if has_control_chars(raw):
        raise ValueError(f"{label} must not contain control characters")
    if not raw.strip():
        raise ValueError(f"{label} must not be empty")
    if _unsafe_windows_name(Path(raw).name):
        raise ValueError(f"{label} must not name a Windows device or end with a dot: {raw}")
    if raw.startswith("~"):
        seps = _platform_separators()
        is_current = raw == "~" or any(raw.startswith(f"~{sep}") for sep in seps)
        if is_current or (os.name != "nt" and not raw.startswith("~\\")):
            if not has_available_home(raw):
                raise _home_error(label, raw)
            if os.name == "nt" and os.path.splitdrive(raw[1:].lstrip("/\\"))[0]:
                raise ValueError(f"{label} cannot specify a drive after '~': {raw!r}")
            try:
                expanded = os.path.expanduser(raw)
            except (RuntimeError, OSError) as exc:
                raise _home_error(label, raw) from exc
            if expanded.startswith("~"):
                home_env = os.environ.get("HOME", "")
                if os.name == "nt" and _valid_home(home_env) and is_current:
                    suffix = raw[2:].lstrip("/\\") if len(raw) > 1 else ""
                    expanded = str(Path(home_env) / suffix if suffix else Path(home_env))
                else:
                    raise _home_error(label, raw)
            if not _valid_home(expanded):
                raise _home_error(label, raw)
            if _unsafe_windows_name(Path(expanded).name):
                raise ValueError(f"{label} must not name a Windows device or end with a dot: {raw}")
            return Path(expanded)
    resolved = Path(raw)
    if anchor_relative_tilde and not resolved.is_absolute() and resolved.parts and resolved.parts[0].startswith("~"):
        return Path.cwd() / resolved
    return resolved


def _check_ancestors(path: Path, *, label: str) -> None:
    for ancestor in path.parents:
        try:
            anc_st = os.lstat(ancestor)
        except FileNotFoundError:
            continue
        except NotADirectoryError as exc:
            raise NotADirectoryError(f"{label} has a non-directory ancestor: {ancestor}") from exc
        if stat.S_ISLNK(anc_st.st_mode):
            try:
                anc_st = os.stat(ancestor)
            except FileNotFoundError as exc:
                raise NotADirectoryError(f"{label} has a non-directory ancestor: {ancestor}") from exc
        if not stat.S_ISDIR(anc_st.st_mode):
            raise NotADirectoryError(f"{label} has a non-directory ancestor: {ancestor}")
        break


def validate_file_target(
    path: Path, *, label: str, raw: str | os.PathLike[str] | None = None, must_exist: bool = False
) -> Path:
    """Reject directory targets, broken symlinks, non-regular files, and bad ancestors."""
    seps = _platform_separators()
    raw_text = os.fsdecode(os.fspath(raw)) if raw is not None else str(path)
    if _unsafe_windows_name(Path(raw_text).name):
        raise ValueError(f"{label} must not name a Windows device or end with a dot: {raw_text}")
    bare_home = raw_text == "~" or (
        os.name != "nt" and raw_text.startswith("~") and not raw_text.startswith("~\\") and "/" not in raw_text
    )
    if raw_text.endswith(seps) or bare_home or raw_text in (".", "..") or any(raw_text.endswith((f"{s}.", f"{s}..")) for s in seps):
        raise IsADirectoryError(f"{label} is a directory, expected a file: {raw_text}")
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        _check_ancestors(path, label=label)
        if isinstance(exc, NotADirectoryError):
            raise NotADirectoryError(f"{label} has a non-directory ancestor: {path}") from exc
        if must_exist:
            raise FileNotFoundError(f"{label} not found: {path}") from exc
        return path
    target_st = st
    if stat.S_ISLNK(st.st_mode):
        try:
            target_st = os.stat(path)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"{label} is a broken symlink: {path}") from exc
    if stat.S_ISDIR(target_st.st_mode):
        raise IsADirectoryError(f"{label} is a directory, expected a file: {path}")
    if not stat.S_ISREG(target_st.st_mode):
        raise ValueError(f"{label} must be a regular file: {path}")
    return path


def is_batch_task_dir(directory: Path) -> bool:
    """Return True when *directory* is a task the batch runner would discover.

    Mirrors ``ce_runner.run_task.discover_tasks``: the task directory and
    ``task.yaml`` must resolve strictly inside their containing tasks root and
    the manifest must be a regular file. In-root links keep their position;
    escaping, broken, or non-file entries are skipped before indexing.
    """
    try:
        root = directory.parent.resolve(strict=True)
        task = directory.resolve(strict=True)
        if task == root or not task.is_relative_to(root) or not task.is_dir():
            return False
        manifest = (task / "task.yaml").resolve(strict=True)
        return manifest.is_relative_to(root) and manifest.is_file()
    except (OSError, RuntimeError):
        return False


def validate_dir_target(path: Path, *, label: str, must_exist: bool = False) -> Path:
    """Reject non-directory targets, broken symlinks, missing required dirs, and bad ancestors."""
    if _unsafe_windows_name(path.name):
        raise ValueError(f"{label} must not name a Windows device or end with a dot: {path}")
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        _check_ancestors(path, label=label)
        if isinstance(exc, NotADirectoryError):
            raise NotADirectoryError(f"{label} has a non-directory ancestor: {path}") from exc
        if must_exist:
            raise NotADirectoryError(f"{label} is not a directory: {path}") from exc
        return path
    target_st = st
    if stat.S_ISLNK(st.st_mode):
        try:
            target_st = os.stat(path)
        except FileNotFoundError as exc:
            raise NotADirectoryError(f"{label} is a broken symlink: {path}") from exc
    if not stat.S_ISDIR(target_st.st_mode):
        raise NotADirectoryError(f"{label} is not a directory: {path}")
    return path
