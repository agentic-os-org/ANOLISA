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
"""Validate and expand file and directory paths for worker setup and execution."""
from __future__ import annotations

import os
import stat
import sys
import unicodedata
from pathlib import Path, PurePosixPath, PureWindowsPath


def has_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def _seps() -> tuple[str, ...]:
    return tuple(s for s in (os.sep, os.altsep) if s)


def _raw_str(value: object, *, label: str) -> str:
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError(f"{label} must be a path string, got {type(value).__name__}")
    return os.fsdecode(os.fspath(value))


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


def _valid_home(value: str) -> bool:
    if not value.strip() or has_control_chars(value):
        return False
    path = PureWindowsPath(value) if os.name == "nt" else PurePosixPath(value)
    # PureWindowsPath.is_absolute() accepts a UNC prefix without a server or share.
    if path.drive.startswith("\\\\") and (not path.root or "" in path.drive[2:].split("\\")):
        return False
    return path.is_absolute()


def has_available_home(raw: str = "~") -> bool:
    """Return True when the home directory referenced by *raw* is usable."""
    seps = _seps()
    if raw != "~" and not any(raw.startswith(f"~{sep}") for sep in seps):
        if os.name == "nt" or sys.platform == "win32" or raw.startswith("~\\"):
            return False
        try:
            import pwd
            pw_dir = pwd.getpwnam(raw[1:].split("/", 1)[0]).pw_dir
        except (ImportError, KeyError, AttributeError):
            return False
        return _valid_home(pw_dir)
    for key in (("USERPROFILE", "HOMEPATH", "HOME") if os.name == "nt" else ("HOME",)):
        if key in os.environ:
            val = os.environ[key]
            if key == "HOMEPATH":
                drive = os.environ.get("HOMEDRIVE", "")
                if has_control_chars(drive):
                    return False
                val = os.path.join(drive, val)
            if not _valid_home(val):
                return False
            break
    try:
        home_str = str(Path.home())
    except RuntimeError:
        return False
    return _valid_home(home_str)


def expand_worker_path(value: object, *, label: str) -> Path:
    """Validate and expand *value* without misdirecting ``~`` or trimming spaces."""
    raw = _raw_str(value, label=label)
    if has_control_chars(raw):
        raise ValueError(f"{label} must not contain control characters")
    if not raw.strip():
        raise ValueError(f"{label} must not be empty")
    if raw.startswith("~"):
        seps = _seps()
        if raw == "~" or raw.startswith(tuple(f"~{sep}" for sep in seps)) or (os.name != "nt" and not raw.startswith("~\\")):
            if not has_available_home(raw):
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank")
            try:
                expanded = os.path.expanduser(raw)
            except RuntimeError as exc:
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank") from exc
            if not expanded.strip() or expanded.startswith("~") or has_control_chars(expanded):
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank")
            return Path(expanded)
    resolved = Path(raw)
    if not resolved.is_absolute() and resolved.parts and resolved.parts[0].startswith("~"):
        return Path.cwd() / resolved
    return resolved


def _stat_target(path: Path, *, label: str, must_exist: bool) -> os.stat_result | None:
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        for anc in path.parents:
            try:
                anc_st = os.lstat(anc)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as anc_exc:
                raise ValueError(f"Invalid {label} {path}: {anc_exc}") from anc_exc
            if stat.S_ISLNK(anc_st.st_mode):
                try:
                    anc_st = os.stat(anc)
                except FileNotFoundError:
                    raise ValueError(f"{label} has a non-directory ancestor: {anc}") from None
                except OSError as anc_exc:
                    raise ValueError(f"Invalid {label} {path}: {anc_exc}") from anc_exc
            if not stat.S_ISDIR(anc_st.st_mode):
                raise ValueError(f"{label} has a non-directory ancestor: {anc}") from None
            break
        if isinstance(exc, NotADirectoryError):
            raise ValueError(f"{label} has a non-directory ancestor: {path}") from exc
        if must_exist:
            raise ValueError(f"{label} not found: {path}") from exc
        return None
    except OSError as exc:
        raise ValueError(f"Invalid {label} {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        try:
            return os.stat(path)
        except FileNotFoundError as exc:
            raise ValueError(f"{label} is a broken symlink: {path}") from exc
        except OSError as exc:
            raise ValueError(f"Invalid {label} {path}: {exc}") from exc
    return st


def validate_file_path(value: object, *, label: str, must_exist: bool = False) -> Path:
    path = expand_worker_path(value, label=label)
    raw = _raw_str(value, label=label)
    seps = _seps()
    bare_home = raw == "~" or (
        os.name != "nt" and raw.startswith("~") and not raw.startswith("~\\") and "/" not in raw
    )
    if bare_home or raw.endswith(seps) or raw in (".", "..") or any(raw.endswith((f"{s}.", f"{s}..")) for s in seps):
        raise ValueError(f"{label} must be a file path, not a directory: {raw}")
    if _unsafe_windows_name(path.name):
        raise ValueError(f"{label} must not name a Windows device or end with a dot: {raw}")
    st = _stat_target(path, label=label, must_exist=must_exist)
    if st is not None:
        if stat.S_ISDIR(st.st_mode):
            raise ValueError(f"{label} must be a file, not a directory: {path}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{label} must be a regular file: {path}")
    return path


def validate_dir_path(value: object, *, label: str, must_exist: bool = False) -> Path:
    path = expand_worker_path(value, label=label)
    raw = _raw_str(value, label=label)
    if _unsafe_windows_name(path.name):
        raise ValueError(f"{label} must not name a Windows device or end with a dot: {raw}")
    st = _stat_target(path, label=label, must_exist=must_exist)
    if st is not None and not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"{label} must be a directory: {path}")
    return path


def resolve_openclaw_config_target(config_path: str | os.PathLike[str] | None = None, *, label: str = "config_path") -> Path:
    if config_path is not None:
        return validate_file_path(config_path, label=label)
    raw_env = os.environ.get("OPENCLAW_CONFIG")
    if raw_env is not None:
        if has_control_chars(raw_env):
            raise ValueError("OPENCLAW_CONFIG must not contain control characters")
        if raw_env.strip():
            return validate_file_path(raw_env, label="OPENCLAW_CONFIG")
    if not has_available_home("~"):
        raise ValueError("Cannot resolve default openclaw config path: home directory is unavailable or blank")
    return validate_file_path(Path.home() / ".openclaw" / "openclaw.json", label=label)
