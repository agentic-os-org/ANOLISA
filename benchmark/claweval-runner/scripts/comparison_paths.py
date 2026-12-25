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

"""Shared path validation helpers for standalone ClawEval comparison scripts."""

from __future__ import annotations

import os
import stat
import sys
import unicodedata
from pathlib import Path


def path_separators() -> tuple[str, ...]:
    """Return active platform path separators without assuming '\\' on POSIX."""
    return tuple(sep for sep in (os.sep, os.altsep) if sep)


def _is_current_user_tilde(raw: str) -> bool:
    return raw == "~" or any(raw.startswith(f"~{sep}") for sep in path_separators())


def has_control_chars(value: str) -> bool:
    """Return True if *value* contains any Unicode Cc control character."""
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _valid_home_value(value: str) -> bool:
    return bool(value.strip()) and not has_control_chars(value)


def _has_available_home(raw: str) -> bool:
    """Return True when the home directory referenced by a leading '~' is usable."""
    is_current = _is_current_user_tilde(raw)
    if sys.platform == "win32":
        if not is_current:
            return False
        if "USERPROFILE" in os.environ:
            return _valid_home_value(os.environ["USERPROFILE"])
        if "HOMEPATH" in os.environ:
            return _valid_home_value(os.environ["HOMEPATH"]) and not has_control_chars(
                os.environ.get("HOMEDRIVE", "")
            )
        return _valid_home_value(os.environ.get("HOME", ""))
    if is_current and "HOME" in os.environ:
        return _valid_home_value(os.environ["HOME"])
    try:
        import pwd

        entry = (
            pwd.getpwuid(os.getuid())
            if is_current
            else pwd.getpwnam(raw[1:].split(os.sep, 1)[0])
        )
        return _valid_home_value(entry.pw_dir)
    except (ImportError, KeyError, AttributeError):
        return False


def _validate_raw(path: str | os.PathLike[str], *, label: str) -> str:
    raw = os.fsdecode(os.fspath(path))
    if not raw.strip():
        raise ValueError(f"{label} must not be empty")
    if has_control_chars(raw):
        raise ValueError(f"{label} must not contain control characters")
    return raw


def expand_validated_path(path: str | os.PathLike[str], *, label: str) -> Path:
    """Validate a non-blank, Cc-free path and safely expand a literal leading '~'."""
    raw = _validate_raw(path, label=label)
    if raw.startswith("~") and not _is_current_user_tilde(raw):
        if sys.platform == "win32" or raw.startswith("~\\"):
            candidate = Path(raw)
            return Path.cwd() / candidate if str(candidate).startswith("~") else candidate
    if not raw.startswith("~"):
        candidate = Path(raw)
        return Path.cwd() / candidate if str(candidate).startswith("~") else candidate
    if not _has_available_home(raw):
        raise ValueError(f"cannot expand home directory in {label}: {raw!r}")
    expanded = os.path.expanduser(raw)
    if expanded.startswith("~"):
        home_env = os.environ.get("HOME", "")
        seps = path_separators()
        is_current = raw == "~" or any(raw.startswith(f"~{sep}") for sep in seps)
        if sys.platform == "win32" and is_current and _valid_home_value(home_env):
            suffix = raw[2:].lstrip("".join(seps)) if len(raw) > 1 else ""
            expanded = str(Path(home_env) / suffix if suffix else Path(home_env))
        else:
            raise ValueError(f"cannot expand home directory in {label}: {raw!r}")
    if has_control_chars(expanded):
        raise ValueError(f"{label} resolves to a path containing control characters")
    return Path(expanded)


def resolve_file_path(
    path: str | os.PathLike[str],
    *,
    label: str,
    reject_windows_trailing_dot_space: bool = False,
) -> Path:
    """Validate and expand a path that must name a file rather than a directory."""
    raw = _validate_raw(path, label=label)
    if raw == "~" or raw.endswith(path_separators()) or os.path.basename(raw) in ("", ".", ".."):
        raise ValueError(f"must name a file, not a directory: {raw!r}")
    expanded = expand_validated_path(raw, label=label)
    expanded_raw = os.fspath(expanded)
    name = os.path.basename(expanded_raw)
    if name in ("", ".", ".."):
        raise ValueError(f"must name a file, not a directory: {raw!r}")
    if (
        reject_windows_trailing_dot_space
        and os.name == "nt"
        and not expanded_raw.startswith("\\\\?\\")
        and name.endswith((" ", "."))
    ):
        raise ValueError(f"trailing space or dot in Windows file name: {raw!r}")
    return expanded


def validate_parent_ancestors(target: Path, *, label: str) -> None:
    """Reject any existing ancestor of *target* that is not a traversable directory."""
    for ancestor in reversed(target.parents):
        try:
            st = os.lstat(ancestor)
        except FileNotFoundError:
            break
        except OSError as exc:
            raise ValueError(f"{label} has invalid ancestor {ancestor}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            try:
                st = os.stat(ancestor)
            except OSError as exc:
                raise ValueError(f"{label} has broken symlink ancestor {ancestor}: {exc}") from exc
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"{label} has non-directory ancestor: {ancestor}")
