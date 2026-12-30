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

"""Path validation helpers for trace conversion and MCP bridge entrypoints."""

from __future__ import annotations

import os
import stat
import unicodedata
from pathlib import Path


def _has_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def _platform_separators() -> tuple[str, ...]:
    return tuple(sep for sep in (os.sep, os.altsep) if sep)


def _is_complete_unc_share(drive: str) -> bool:
    """Return whether a UNC drive names both a server and a share."""
    parts = drive[2:].split("\\")
    return len(parts) >= 2 and bool(parts[0]) and bool(parts[1])


def _valid_home(value: str) -> bool:
    """Return whether *value* is an absolute, nonblank home without control characters."""
    if not isinstance(value, str) or not value.strip() or _has_control_chars(value):
        return False
    if os.name == "nt":
        import ntpath

        if not ntpath.isabs(value):
            return False
        drive, _tail = ntpath.splitdrive(value)
        if drive.startswith("\\\\") and not _is_complete_unc_share(drive):
            return False
        return True
    return os.path.isabs(value)


def _valid_expanded_home(expanded: str) -> bool:
    """Return whether an expanded home path is absolute and still a file target."""
    if not isinstance(expanded, str) or expanded.startswith("~"):
        return False
    return _valid_home(expanded) and not expanded.endswith(_platform_separators())


def _home_env_keys() -> tuple[str, ...]:
    return ("USERPROFILE", "HOMEPATH", "HOME") if os.name == "nt" else ("HOME",)


def _valid_home_env(key: str) -> bool:
    """Validate one home environment variable, including the HOMEDRIVE/HOMEPATH pair."""
    value = os.environ.get(key)
    if value is None or not _valid_home(value):
        return False
    if key == "HOMEPATH":
        drive = os.environ.get("HOMEDRIVE", "")
        if _has_control_chars(drive) or not _valid_home(drive + value):
            return False
    return True


def _is_current_user_tilde(raw: str) -> bool:
    return raw == "~" or any(raw.startswith(f"~{sep}") for sep in _platform_separators())


def _is_bare_home_target(raw: str) -> bool:
    return raw == "~" or (
        os.name != "nt" and raw.startswith("~") and not raw.startswith("~\\") and "/" not in raw
    )


def _has_available_home(raw: str = "~") -> bool:
    if not _is_current_user_tilde(raw):
        if os.name == "nt" or raw.startswith("~\\"):
            return False
        try:
            import pwd

            getpwnam = getattr(pwd, "getpwnam", None)
            if not callable(getpwnam):
                return False
            return _valid_home(getpwnam(raw[1:].split("/", 1)[0]).pw_dir)
        except (ImportError, KeyError, AttributeError):
            return False
    for key in _home_env_keys():
        if key in os.environ:
            if not _valid_home_env(key):
                return False
            break
    try:
        home_str = str(Path.home())
    except (RuntimeError, OSError):
        return False
    return _valid_home(home_str)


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


def normalize_runtime_file_path(raw_path: str | os.PathLike[str], *, label: str) -> str:
    """Validate syntax and expand leading ``~`` without trimming literal whitespace."""
    raw = os.fspath(raw_path) if isinstance(raw_path, os.PathLike) else raw_path
    if not isinstance(raw, str):
        raise ValueError(f"{label} must be a non-empty file path")
    if _has_control_chars(raw):
        raise ValueError(f"{label} must not contain control characters")
    if not raw.strip():
        raise ValueError(f"{label} must be a non-empty file path")
    seps = _platform_separators()
    if raw.endswith(seps) or raw in (".", "..") or any(raw.endswith((f"{s}.", f"{s}..")) for s in seps):
        raise ValueError(f"{label} must be a file path, not a directory: {raw}")
    if raw.startswith("~"):
        is_current = _is_current_user_tilde(raw)
        if is_current or (os.name != "nt" and not raw.startswith("~\\")):
            if not _has_available_home(raw):
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank")
            if _is_bare_home_target(raw):
                raise ValueError(f"{label} must be a file path, not a directory: {raw}")
            try:
                expanded = str(Path(raw).expanduser())
            except RuntimeError as exc:
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank") from exc
            if expanded.startswith("~"):
                home_env = os.environ.get("HOME", "")
                if os.name == "nt" and is_current and _valid_home(home_env):
                    suffix = raw[2:].lstrip("/\\") if len(raw) > 1 else ""
                    expanded = str(Path(home_env) / suffix if suffix else Path(home_env))
                else:
                    raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank")
            if not _valid_expanded_home(expanded):
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank")
            if expanded.endswith(seps):
                raise ValueError(f"{label} must be a file path, not a directory: {raw}")
            if _unsafe_windows_name(Path(expanded).name):
                raise ValueError(
                    f"{label} must not name a Windows device or end with a dot: {raw}"
                )
            return expanded
    candidate = Path(raw)
    if _unsafe_windows_name(candidate.name):
        raise ValueError(f"{label} must not name a Windows device or end with a dot: {raw}")
    if not candidate.is_absolute() and candidate.parts and candidate.parts[0].startswith("~"):
        return str(Path.cwd() / candidate)
    return raw


def _check_missing_ancestors(candidate: Path, *, label: str, display: str) -> None:
    for ancestor in candidate.parents:
        try:
            anc_st = os.lstat(ancestor)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            raise ValueError(f"Invalid {label} {display}: {exc}") from exc
        if stat.S_ISLNK(anc_st.st_mode):
            try:
                anc_st = os.stat(ancestor)
            except FileNotFoundError:
                raise ValueError(f"{label} parent path is not a directory: {ancestor}") from None
            except OSError as exc:
                raise ValueError(f"Invalid {label} {display}: {exc}") from exc
        if not stat.S_ISDIR(anc_st.st_mode):
            raise ValueError(f"{label} parent path is not a directory: {ancestor}")
        break


def validate_runtime_file_path(raw_path: str | os.PathLike[str], *, label: str, must_exist: bool = True) -> Path:
    """Normalize and validate an input or output file path before I/O or process launch."""
    normalized = normalize_runtime_file_path(raw_path, label=label)
    candidate = Path(normalized)
    try:
        st = os.lstat(candidate)
    except (FileNotFoundError, NotADirectoryError) as exc:
        _check_missing_ancestors(candidate, label=label, display=normalized)
        if isinstance(exc, NotADirectoryError):
            raise ValueError(f"{label} parent path is not a directory: {normalized}") from exc
        if must_exist:
            raise ValueError(f"{label} not found: {normalized}") from exc
        return candidate
    except OSError as exc:
        raise ValueError(f"Invalid {label} {normalized}: {exc}") from exc
    target_st = st
    if stat.S_ISLNK(st.st_mode):
        try:
            target_st = os.stat(candidate)
        except FileNotFoundError as exc:
            raise ValueError(f"{label} not found (broken symlink): {normalized}") from exc
        except OSError as exc:
            raise ValueError(f"Invalid {label} {normalized}: {exc}") from exc
    if stat.S_ISDIR(target_st.st_mode):
        raise ValueError(f"{label} must be a file, not a directory: {normalized}")
    if not stat.S_ISREG(target_st.st_mode):
        raise ValueError(f"{label} must be a regular file: {normalized}")
    return candidate


def validate_output_file_path(
    raw_path: str | os.PathLike[str], *input_paths: str | os.PathLike[str], label: str = "--output"
) -> Path:
    """Validate an output file path, follow existing file symlinks, and block input aliasing."""
    candidate = validate_runtime_file_path(raw_path, label=label, must_exist=False)
    try:
        target = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Invalid {label} {candidate}: {exc}") from exc
    try:
        target_st = os.stat(target)
    except (FileNotFoundError, NotADirectoryError):
        return target
    except OSError as exc:
        raise ValueError(f"Invalid {label} {candidate}: {exc}") from exc
    if stat.S_ISDIR(target_st.st_mode):
        raise ValueError(f"{label} must be a file, not a directory: {candidate}")
    if not stat.S_ISREG(target_st.st_mode):
        raise ValueError(f"Expected a regular trace output file: {candidate}")
    for source in input_paths:
        try:
            if target.samefile(source):
                raise ValueError(f"Trace output would overwrite input: {source}")
        except OSError:
            continue
    return target
