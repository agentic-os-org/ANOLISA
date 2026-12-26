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

"""Select batch artifacts and validate report script path arguments."""

from __future__ import annotations

import os
import stat
import sys
import unicodedata
from pathlib import Path


def has_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def has_non_space_control_chars(text: str) -> bool:
    return any(ch != "\t" and unicodedata.category(ch) == "Cc" for ch in text)


def _platform_separators() -> tuple[str, ...]:
    return tuple(s for s in (os.sep, os.altsep) if s)


def has_available_home(raw: str = "~") -> bool:
    """Return True when the home directory referenced by *raw* is usable."""
    is_current = raw == "~" or any(raw.startswith(f"~{s}") for s in _platform_separators())
    if not is_current:
        if sys.platform == "win32":
            return False
        sep_idx = raw.find(os.sep)
        user = raw[1:] if sep_idx < 0 else raw[1:sep_idx]
        try:
            import pwd

            pw_dir = pwd.getpwnam(user).pw_dir
        except (ImportError, KeyError, AttributeError):
            return False
        return bool(pw_dir.strip()) and not has_control_chars(pw_dir)

    for key in (("USERPROFILE", "HOMEPATH", "HOME") if os.name == "nt" else ("HOME",)):
        if key in os.environ:
            val = os.environ[key]
            if not val.strip() or has_control_chars(val):
                return False
            if key == "HOMEPATH" and has_control_chars(os.environ.get("HOMEDRIVE", "")):
                return False
            break
    try:
        home_str = str(Path.home())
    except RuntimeError:
        return False
    return bool(home_str.strip()) and not has_control_chars(home_str)


def expand_report_path(
    path: str | os.PathLike[str], *, flag: str, anchor_relative_tilde: bool = True
) -> Path:
    """Validate and expand *path* without misdirecting ``~`` or trimming spaces."""
    raw = os.fsdecode(os.fspath(path))
    if not raw.strip():
        raise ValueError(f"{flag} must not be empty")
    if "\x00" in raw:
        raise ValueError(f"{flag} must not contain NUL bytes")
    if has_control_chars(raw):
        raise ValueError(f"{flag} must not contain control characters")
    if raw.startswith("~"):
        tilde_prefixes = tuple(f"~{sep}" for sep in _platform_separators())
        if raw == "~" or raw.startswith(tilde_prefixes) or os.name != "nt":
            if not has_available_home(raw):
                raise ValueError(f"Cannot resolve {flag}: home directory is unavailable or blank")
            try:
                expanded = os.path.expanduser(raw)
            except RuntimeError as exc:
                raise ValueError(
                    f"Cannot resolve {flag}: home directory is unavailable or blank"
                ) from exc
            if expanded.startswith("~") or has_control_chars(expanded):
                raise ValueError(f"Cannot resolve {flag}: home directory is unavailable or blank")
            return Path(expanded)
    resolved = Path(raw)
    if anchor_relative_tilde and not resolved.is_absolute() and resolved.parts and resolved.parts[0].startswith("~"):
        return Path.cwd() / resolved
    return resolved


def _is_dir_entry(path: Path, st: os.stat_result) -> bool:
    return stat.S_ISDIR(st.st_mode) or (stat.S_ISLNK(st.st_mode) and path.is_dir())


def _check_ancestors(path: Path, *, flag: str) -> None:
    for ancestor in path.parents:
        try:
            anc_st = os.lstat(ancestor)
        except FileNotFoundError:
            continue
        except NotADirectoryError as exc:
            raise NotADirectoryError(f"{flag} has a non-directory ancestor: {ancestor}") from exc
        if not _is_dir_entry(ancestor, anc_st):
            raise NotADirectoryError(f"{flag} has a non-directory ancestor: {ancestor}")
        break


def validate_file_target(path: Path, *, flag: str, raw: str | os.PathLike[str] | None = None) -> None:
    """Reject directory targets, trailing platform separators, and bad ancestors."""
    if raw is not None and os.fsdecode(os.fspath(raw)).endswith(_platform_separators()):
        raise IsADirectoryError(f"{flag} is a directory: {raw}")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        _check_ancestors(path, flag=flag)
        return
    except NotADirectoryError as exc:
        raise NotADirectoryError(f"{flag} has a non-directory ancestor: {path}") from exc
    if _is_dir_entry(path, st):
        raise IsADirectoryError(f"{flag} is a directory: {path}")


def validate_dir_target(path: Path, *, flag: str) -> None:
    """Reject existing non-directory targets and non-directory ancestors."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        _check_ancestors(path, flag=flag)
        return
    except NotADirectoryError as exc:
        raise NotADirectoryError(f"{flag} has a non-directory ancestor: {path}") from exc
    if not _is_dir_entry(path, st):
        raise NotADirectoryError(f"{flag} is not a directory: {path}")


def find_latest_batch_dir(trace_root: Path) -> Path | None:
    """Accept a batch directory or find the child with the newest batch results."""
    try:
        if (trace_root / "batch_results.json").is_file():
            return trace_root
        if not trace_root.is_dir():
            return None
        entries = list(trace_root.iterdir())
    except OSError:
        return None

    candidates: list[tuple[int, int, str, Path]] = []
    for child in entries:
        try:
            results = child / "batch_results.json"
            if child.is_dir() and results.is_file():
                candidates.append(
                    (results.stat().st_mtime_ns, child.stat().st_mtime_ns, child.name, child)
                )
        except OSError:
            continue
    newest = max(candidates, key=lambda item: item[:3], default=None)
    return newest[3] if newest is not None else None
