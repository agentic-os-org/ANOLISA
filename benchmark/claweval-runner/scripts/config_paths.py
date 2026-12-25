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
import sys
import unicodedata
from pathlib import Path


def has_control_chars(text: str) -> bool:
    """Return True if *text* contains any Unicode ``Cc`` control character."""
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def _platform_separators() -> tuple[str, ...]:
    return tuple(s for s in (os.sep, os.altsep) if s)


def _is_current_user_tilde(raw: str) -> bool:
    return raw == "~" or any(raw.startswith(f"~{sep}") for sep in _platform_separators())


def has_available_home(raw: str = "~") -> bool:
    """Return True when the home directory referenced by a leading '~' is usable."""
    is_current = _is_current_user_tilde(raw)
    if os.name == "nt":
        if not is_current:
            return False
        for key in ("USERPROFILE", "HOMEPATH"):
            if key in os.environ:
                val = os.environ[key]
                if not val.strip() or has_control_chars(val):
                    return False
                if key == "HOMEPATH" and has_control_chars(os.environ.get("HOMEDRIVE", "")):
                    return False
                return True
        if is_current and "HOME" in os.environ:
            val = os.environ["HOME"]
            return bool(val.strip()) and not has_control_chars(val)
    elif is_current and "HOME" in os.environ:
        val = os.environ["HOME"]
        return bool(val.strip()) and not has_control_chars(val)
    elif not is_current:
        if sys.platform == "win32":
            return False
        username = raw[1:].split("/", 1)[0]
        try:
            import pwd

            pw_dir = pwd.getpwnam(username).pw_dir
            return bool(pw_dir.strip()) and not has_control_chars(pw_dir)
        except (ImportError, KeyError, AttributeError):
            return False
    try:
        home_str = str(Path.home())
    except RuntimeError:
        return False
    return bool(home_str.strip()) and not has_control_chars(home_str)


def expand_config_path(path: str | Path, *, label: str = "config path") -> Path:
    """Validate and expand *path* without misdirecting ``~`` or trimming spaces."""
    raw = os.fsdecode(os.fspath(path))
    if not raw.strip():
        raise ValueError(f"{label} must not be empty")
    if "\x00" in raw:
        raise ValueError(f"{label} must not contain NUL bytes")
    if has_control_chars(raw):
        raise ValueError(f"{label} must not contain control characters")
    if raw.startswith("~") and not _is_current_user_tilde(raw):
        if os.name == "nt" or raw.startswith("~\\"):
            resolved = Path(raw)
            return Path.cwd() / resolved if str(resolved).startswith("~") else resolved
    if raw.startswith("~"):
        if not has_available_home(raw):
            raise ValueError(
                f"cannot expand home directory in {label}: home directory is unavailable or blank"
            )
        expanded = os.path.expanduser(raw)
        if expanded.startswith("~"):
            home_env = os.environ.get("HOME", "")
            if (
                os.name == "nt"
                and home_env.strip()
                and not has_control_chars(home_env)
                and _is_current_user_tilde(raw)
            ):
                suffix = raw[2:].lstrip("/\\") if len(raw) > 1 else ""
                return Path(home_env) / suffix if suffix else Path(home_env)
            raise ValueError(
                f"cannot expand home directory in {label}: home directory is unavailable or blank"
            )
        if has_control_chars(expanded):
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
        if not stat.S_ISDIR(anc_st.st_mode) and not (
            stat.S_ISLNK(anc_st.st_mode) and ancestor.is_dir()
        ):
            raise ValueError(f"{label} has a non-directory ancestor: {ancestor}")
        break


def validate_file_target(
    path: Path, *, raw: str | Path | None = None, label: str = "config path"
) -> None:
    """Reject trailing platform separators, directories, and non-directory ancestors."""
    seps = _platform_separators()
    if raw is not None:
        raw_str = os.fsdecode(os.fspath(raw))
        if (
            raw_str.endswith(seps)
            or raw_str.endswith(tuple(f"{sep}." for sep in seps))
            or raw_str.endswith(tuple(f"{sep}.." for sep in seps))
        ):
            raise IsADirectoryError(f"{label} is a directory: {raw_str}")
    if path.name in (".", ".."):
        raise IsADirectoryError(f"{label} is a directory: {path}")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        _check_existing_ancestors(path, label=label)
        return
    except NotADirectoryError as exc:
        raise ValueError(f"{label} has a non-directory ancestor: {path}") from exc
    if stat.S_ISDIR(st.st_mode) or (stat.S_ISLNK(st.st_mode) and path.is_dir()):
        raise IsADirectoryError(f"{label} is a directory: {path}")


def validate_dir_target(path: Path, *, label: str = "--config-dir") -> None:
    """Reject non-directory targets and non-directory ancestors for directory flags."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        _check_existing_ancestors(path, label=label)
        return
    except NotADirectoryError as exc:
        raise ValueError(f"{label} has a non-directory ancestor: {path}") from exc
    if not stat.S_ISDIR(st.st_mode) and not (
        stat.S_ISLNK(st.st_mode) and path.is_dir()
    ):
        raise ValueError(f"{label} is not a directory: {path}")
