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

"""Shared path validation for ClawEval OpenClaw and model config scripts."""

from __future__ import annotations

import os
import stat
import unicodedata
from pathlib import Path


def has_control_chars(text: str) -> bool:
    """Return True if *text* contains any Unicode ``Cc`` control character."""
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def _platform_separators() -> tuple[str, ...]:
    return tuple(s for s in (os.sep, os.altsep) if s)


def _is_current_user_tilde(raw: str) -> bool:
    return raw == "~" or any(raw.startswith(f"~{sep}") for sep in _platform_separators())


def _is_bare_home_target(raw: str) -> bool:
    return raw == "~" or (
        os.name != "nt" and raw.startswith("~") and not raw.startswith("~\\") and "/" not in raw
    )


def _usable_home(value: str) -> bool:
    # A relative home would redirect cleanup into the working directory.
    path = Path(value)
    # Path.is_absolute() can accept a UNC prefix without a server or share.
    if path.drive.startswith("\\\\") and (not path.root or "" in path.drive[2:].split("\\")):
        return False
    return not has_control_chars(value) and path.is_absolute()


def has_available_home(raw: str = "~") -> bool:
    """Return True when the home directory referenced by a leading '~' is usable."""
    if not raw.startswith("~") or has_control_chars(raw):
        return False
    is_current = _is_current_user_tilde(raw)
    if not is_current and (os.name == "nt" or raw.startswith("~\\")):
        return False
    if os.name == "nt":
        for key in ("USERPROFILE", "HOMEPATH"):
            if key in os.environ:
                val = os.environ[key]
                if key == "HOMEPATH":
                    drive = os.environ.get("HOMEDRIVE", "")
                    if has_control_chars(drive):
                        return False
                    val = os.path.join(drive, val)
                return _usable_home(val)
        return _usable_home(os.environ.get("HOME", ""))
    elif is_current and "HOME" in os.environ:
        return _usable_home(os.environ["HOME"])
    elif not is_current:
        username = raw[1:].split("/", 1)[0]
        try:
            import pwd

            getpwnam = getattr(pwd, "getpwnam", None)
            if not callable(getpwnam):
                return False
            pw_dir = getpwnam(username).pw_dir
            return _usable_home(pw_dir)
        except (ImportError, KeyError, AttributeError, OSError):
            return False
    try:
        home_str = str(Path.home())
    except RuntimeError:
        return False
    return _usable_home(home_str)


def expand_config_path(path: str | Path, *, label: str = "config path") -> Path:
    """Validate and expand *path* without misdirecting ``~`` or trimming spaces."""
    raw = os.fsdecode(os.fspath(path))
    if "\x00" in raw:
        raise ValueError(f"{label} must not contain NUL bytes")
    if has_control_chars(raw):
        raise ValueError(f"{label} must not contain control characters")
    if not raw.strip():
        raise ValueError(f"{label} must not be empty")
    if raw.startswith("~"):
        is_current = _is_current_user_tilde(raw)
        if is_current or (os.name != "nt" and not raw.startswith("~\\")):
            if not has_available_home(raw):
                raise ValueError(
                    f"cannot expand home directory in {label}: home directory is unavailable or blank"
                )
            if os.name == "nt" and os.path.splitdrive(raw[1:].lstrip("/\\"))[0]:
                raise ValueError(f"{label} cannot specify a drive after '~': {raw!r}")
            try:
                expanded = os.path.expanduser(raw)
            except (RuntimeError, OSError) as exc:
                raise ValueError(
                    f"cannot expand home directory in {label}: home directory is unavailable or blank"
                ) from exc
            if expanded.startswith("~"):
                home_env = os.environ.get("HOME", "")
                if os.name == "nt" and is_current and _usable_home(home_env):
                    suffix = raw[2:].lstrip("/\\") if len(raw) > 1 else ""
                    return Path(home_env) / suffix if suffix else Path(home_env)
                raise ValueError(
                    f"cannot expand home directory in {label}: home directory is unavailable or blank"
                )
            if not _usable_home(expanded):
                raise ValueError(
                    f"cannot expand home directory in {label}: home directory is unavailable or blank"
                )
            return Path(expanded)
    resolved = Path(raw)
    if not resolved.is_absolute() and resolved.parts and resolved.parts[0].startswith("~"):
        return Path.cwd() / resolved
    return resolved


def _check_existing_ancestors(path: Path, *, label: str) -> None:
    for ancestor in path.parents:
        try:
            anc_st = os.lstat(ancestor)
        except FileNotFoundError:
            continue
        except NotADirectoryError as exc:
            raise ValueError(f"{label} has a non-directory ancestor: {ancestor}") from exc
        if stat.S_ISLNK(anc_st.st_mode):
            try:
                anc_st = os.stat(ancestor)
            except FileNotFoundError:
                raise ValueError(f"{label} has a non-directory ancestor: {ancestor}") from None
        if not stat.S_ISDIR(anc_st.st_mode):
            raise ValueError(f"{label} has a non-directory ancestor: {ancestor}")
        break


def validate_file_target(
    path: Path, *, raw: str | Path | None = None, label: str = "config path"
) -> None:
    """Reject directory targets, broken symlinks, non-regular files, and bad ancestors."""
    seps = _platform_separators()
    raw_str = os.fsdecode(os.fspath(raw)) if raw is not None else str(path)
    if (
        raw_str.endswith(seps)
        or _is_bare_home_target(raw_str)
        or raw_str in (".", "..")
        or any(raw_str.endswith((f"{sep}.", f"{sep}..")) for sep in seps)
        or path.name in (".", "..")
    ):
        raise IsADirectoryError(f"{label} is a directory: {raw_str}")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        _check_existing_ancestors(path, label=label)
        return
    except NotADirectoryError as exc:
        raise ValueError(f"{label} has a non-directory ancestor: {path}") from exc
    target_st = st
    if stat.S_ISLNK(st.st_mode):
        try:
            target_st = os.stat(path)
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"{label} is a broken symlink: {path}") from exc
    if stat.S_ISDIR(target_st.st_mode):
        raise IsADirectoryError(f"{label} is a directory: {path}")
    if not stat.S_ISREG(target_st.st_mode):
        raise ValueError(f"{label} must be a regular file: {path}")


def validate_dir_target(path: Path, *, label: str = "--config-dir") -> None:
    """Reject non-directory targets, broken symlinks, and non-directory ancestors."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        _check_existing_ancestors(path, label=label)
        return
    except NotADirectoryError as exc:
        raise ValueError(f"{label} has a non-directory ancestor: {path}") from exc
    target_st = st
    if stat.S_ISLNK(st.st_mode):
        try:
            target_st = os.stat(path)
        except FileNotFoundError as exc:
            raise ValueError(f"{label} is a broken symlink: {path}") from exc
    if not stat.S_ISDIR(target_st.st_mode):
        raise ValueError(f"{label} is not a directory: {path}")
