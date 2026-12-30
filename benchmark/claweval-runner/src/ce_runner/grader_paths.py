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

"""Path validation helpers shared by ``grader_runner`` and ``pipeline``."""

from __future__ import annotations

import json
import os
import stat
import unicodedata
from pathlib import Path
from typing import Any


def _has_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def _platform_separators() -> tuple[str, ...]:
    return tuple(sep for sep in (os.sep, os.altsep) if sep)


def _valid_home(value: str) -> bool:
    path = Path(value)
    # Path.is_absolute() can accept a UNC prefix without a server or share.
    if path.drive.startswith("\\\\") and (not path.root or "" in path.drive[2:].split("\\")):
        return False
    return bool(value.strip()) and not _has_control_chars(value) and path.is_absolute()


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
            return callable(getpwnam) and _valid_home(getpwnam(raw[1:].split("/", 1)[0]).pw_dir)
        except (ImportError, KeyError, AttributeError):
            return False
    for key in (("USERPROFILE", "HOMEPATH", "HOME") if os.name == "nt" else ("HOME",)):
        if key in os.environ:
            value = os.environ[key]
            if key == "HOMEPATH":
                drive = os.environ.get("HOMEDRIVE", "")
                if _has_control_chars(drive):
                    return False
                value = os.path.join(drive, value)
            if not _valid_home(value):
                return False
            break
    try:
        home_str = str(Path.home())
    except RuntimeError:
        return False
    return _valid_home(home_str)


def normalize_grader_file_path(raw_path: str | os.PathLike[str], *, label: str) -> str:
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
            if not _valid_home(expanded):
                raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank")
            if expanded.endswith(seps):
                raise ValueError(f"{label} must be a file path, not a directory: {raw}")
            return expanded
    candidate = Path(raw)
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


def validate_grader_file_path(raw_path: str | os.PathLike[str], *, label: str, must_exist: bool = True) -> Path:
    """Normalize and check a grader file path before file or subprocess side effects."""
    normalized = normalize_grader_file_path(raw_path, label=label)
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


def _reject_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


def load_env_snapshot_file(raw_path: str | os.PathLike[str], *, label: str = "--env-snapshot") -> dict[str, Any]:
    """Validate and load a JSON object from ``--env-snapshot``."""
    snapshot_path = validate_grader_file_path(raw_path, label=label, must_exist=True)

    def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        # A repeated ID or nested exit code can hide a different trial or a
        # timeout. Field names can include private paths and command lines.
        record = dict(pairs)
        if len(record) != len(pairs):
            raise ValueError(
                f"Failed to read {label} {snapshot_path}: duplicate JSON field"
            )
        return record

    try:
        with open(snapshot_path, encoding="utf-8-sig") as handle:
            payload = json.load(
                handle, object_pairs_hook=unique_fields, parse_constant=_reject_constant
            )
    except RecursionError as exc:
        raise ValueError(
            f"Failed to read {label} {snapshot_path}: JSON nesting exceeds the decoder limit"
        ) from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Failed to read {label} {snapshot_path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must contain a JSON object: {snapshot_path}")
    return payload
