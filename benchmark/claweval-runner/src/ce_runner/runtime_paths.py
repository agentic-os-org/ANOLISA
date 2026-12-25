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


def _has_available_home() -> bool:
    for key in (("USERPROFILE", "HOMEPATH", "HOME") if os.name == "nt" else ("HOME",)):
        if key in os.environ:
            if not os.environ[key].strip() or _has_control_chars(os.environ[key]):
                return False
            if key == "HOMEPATH" and _has_control_chars(os.environ.get("HOMEDRIVE", "")):
                return False
            break
    try:
        home_str = str(Path.home())
    except RuntimeError:
        return False
    return bool(home_str.strip()) and not _has_control_chars(home_str)


def normalize_runtime_file_path(raw_path: str | os.PathLike[str], *, label: str) -> str:
    """Validate syntax and expand leading ``~`` without trimming literal whitespace."""
    raw = os.fspath(raw_path) if isinstance(raw_path, os.PathLike) else raw_path
    if not isinstance(raw, str):
        raise ValueError(f"{label} must be a non-empty file path")
    if _has_control_chars(raw):
        raise ValueError(f"{label} must not contain control characters")
    if not raw.strip():
        raise ValueError(f"{label} must be a non-empty file path")
    seps = tuple(sep for sep in (os.sep, os.altsep) if sep)
    if raw.endswith(seps) or raw in (".", "..") or any(raw.endswith((f"{s}.", f"{s}..")) for s in seps):
        raise ValueError(f"{label} must be a file path, not a directory: {raw}")
    if raw.startswith("~"):
        needs_home = os.name == "nt" or raw == "~" or raw.startswith(tuple(f"~{s}" for s in seps))
        if needs_home and not _has_available_home():
            raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank")
        if raw == "~":
            raise ValueError(f"{label} must be a file path, not a directory: {raw}")
        try:
            expanded = str(Path(raw).expanduser())
        except RuntimeError as exc:
            raise ValueError(f"Cannot resolve {label}: home directory is unavailable or blank") from exc
        if not expanded.strip() or _has_control_chars(expanded) or expanded.startswith("~"):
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
            anc_is_dir = stat.S_ISDIR(anc_st.st_mode) or (stat.S_ISLNK(anc_st.st_mode) and ancestor.is_dir())
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            raise ValueError(f"Invalid {label} {display}: {exc}") from exc
        if not anc_is_dir:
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
