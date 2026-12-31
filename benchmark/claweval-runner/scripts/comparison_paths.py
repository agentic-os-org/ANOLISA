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
import unicodedata
from pathlib import Path


def path_separators() -> tuple[str, ...]:
    """Return active platform path separators without assuming '\\' on POSIX."""
    return tuple(sep for sep in (os.sep, os.altsep) if sep)


def has_control_chars(value: str) -> bool:
    """Return True if *value* contains any Unicode Cc control character."""
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _valid_home_value(value: str) -> bool:
    path = Path(value)
    # Path.is_absolute() can accept a UNC prefix without a server or share.
    if path.drive.startswith("\\\\") and (not path.root or "" in path.drive[2:].split("\\")):
        return False
    return not has_control_chars(value) and path.is_absolute()


def _is_current_user_tilde(raw: str) -> bool:
    return raw == "~" or any(raw.startswith(f"~{sep}") for sep in path_separators())


def _is_bare_home_target(raw: str) -> bool:
    return raw == "~" or (
        os.name != "nt" and raw.startswith("~") and not raw.startswith("~\\") and "/" not in raw
    )


def _has_available_home(raw: str) -> bool:
    """Return True when the home directory referenced by a leading '~' is usable."""
    if not raw.startswith("~") or has_control_chars(raw):
        return False
    is_current = _is_current_user_tilde(raw)
    if not is_current and (os.name == "nt" or raw.startswith("~\\")):
        return False
    if os.name == "nt":
        if "USERPROFILE" in os.environ:
            return _valid_home_value(os.environ["USERPROFILE"])
        if "HOMEPATH" in os.environ:
            drive = os.environ.get("HOMEDRIVE", "")
            if has_control_chars(drive):
                return False
            return _valid_home_value(os.path.join(drive, os.environ["HOMEPATH"]))
        return _valid_home_value(os.environ.get("HOME", ""))
    if is_current and "HOME" in os.environ:
        return _valid_home_value(os.environ["HOME"])
    try:
        import pwd

        if is_current:
            getuid = getattr(os, "getuid", None)
            getpwuid = getattr(pwd, "getpwuid", None)
            return callable(getuid) and callable(getpwuid) and _valid_home_value(getpwuid(getuid()).pw_dir)
        getpwnam = getattr(pwd, "getpwnam", None)
        return callable(getpwnam) and _valid_home_value(getpwnam(raw[1:].split("/", 1)[0]).pw_dir)
    except (ImportError, KeyError, AttributeError, OSError):
        return False


def _validate_raw(path: str | os.PathLike[str], *, label: str) -> str:
    raw = os.fsdecode(os.fspath(path))
    if has_control_chars(raw):
        raise ValueError(f"{label} must not contain control characters")
    if not raw.strip():
        raise ValueError(f"{label} must not be empty")
    return raw


def expand_validated_path(path: str | os.PathLike[str], *, label: str) -> Path:
    """Validate a non-blank, Cc-free path and safely expand a literal leading '~'."""
    raw = _validate_raw(path, label=label)
    if raw.startswith("~"):
        is_current = _is_current_user_tilde(raw)
        if is_current or (os.name != "nt" and not raw.startswith("~\\")):
            if not _has_available_home(raw):
                raise ValueError(f"cannot expand home directory in {label}: {raw!r}")
            if os.name == "nt" and os.path.splitdrive(raw[1:].lstrip("/\\"))[0]:
                raise ValueError(f"{label} cannot specify a drive after '~': {raw!r}")
            try:
                expanded = os.path.expanduser(raw)
            except (RuntimeError, OSError) as exc:
                raise ValueError(f"cannot expand home directory in {label}: {raw!r}") from exc
            if expanded.startswith("~"):
                home_env = os.environ.get("HOME", "")
                if os.name == "nt" and is_current and _valid_home_value(home_env):
                    suffix = raw[2:].lstrip("/\\") if len(raw) > 1 else ""
                    expanded = str(Path(home_env) / suffix if suffix else Path(home_env))
                else:
                    raise ValueError(f"cannot expand home directory in {label}: {raw!r}")
            if not _valid_home_value(expanded):
                raise ValueError(f"cannot expand home directory in {label}: {raw!r}")
            return Path(expanded)
    candidate = Path(raw)
    if not candidate.is_absolute() and candidate.parts and candidate.parts[0].startswith("~"):
        return Path.cwd() / candidate
    return candidate


def resolve_file_path(
    path: str | os.PathLike[str],
    *,
    label: str,
    reject_windows_trailing_dot_space: bool = False,
) -> Path:
    """Validate and expand a path that must name a file rather than a directory."""
    raw = _validate_raw(path, label=label)
    seps = path_separators()
    if (
        _is_bare_home_target(raw)
        or raw.endswith(seps)
        or raw in (".", "..")
        or any(raw.endswith((f"{s}.", f"{s}..")) for s in seps)
    ):
        raise ValueError(f"must name a file, not a directory: {raw!r}")
    expanded = expand_validated_path(raw, label=label)
    expanded_raw = os.fspath(expanded)
    if (
        expanded_raw.endswith(seps)
        or expanded_raw in (".", "..")
        or any(expanded_raw.endswith((f"{s}.", f"{s}..")) for s in seps)
    ):
        raise ValueError(f"must name a file, not a directory: {raw!r}")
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
            except FileNotFoundError as exc:
                raise ValueError(f"{label} has broken symlink ancestor {ancestor}: {exc}") from exc
            except OSError as exc:
                raise ValueError(f"{label} has invalid ancestor {ancestor}: {exc}") from exc
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"{label} has non-directory ancestor: {ancestor}")
