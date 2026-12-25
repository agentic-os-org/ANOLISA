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

"""Shared config path validation for ClawEval model/judge probe scripts."""

from __future__ import annotations

import os
import stat
import unicodedata
from pathlib import Path


def _has_control_chars(text: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def _platform_separators() -> tuple[str, ...]:
    return tuple(s for s in (os.sep, os.altsep) if s)


def _is_current_user_tilde(raw: str) -> bool:
    return raw == "~" or any(raw.startswith(f"~{sep}") for sep in _platform_separators())


def has_available_home() -> bool:
    """Return True when a non-blank, control-free home directory is resolvable."""
    for key in (("USERPROFILE", "HOMEPATH", "HOME") if os.name == "nt" else ("HOME",)):
        if key in os.environ:
            val = os.environ[key]
            if not val.strip() or _has_control_chars(val):
                return False
            if key == "HOMEPATH" and _has_control_chars(os.environ.get("HOMEDRIVE", "")):
                return False
            break
    try:
        home_str = str(Path.home())
    except RuntimeError:
        return False
    return bool(home_str.strip()) and not _has_control_chars(home_str)


def expand_config_path(path: str | Path, *, flag: str = "--config") -> Path:
    """Validate and expand *path* without misdirecting ``~`` or trimming spaces."""
    raw = os.fsdecode(os.fspath(path))
    if not raw.strip():
        raise ValueError(f"{flag} must not be empty")
    if "\x00" in raw:
        raise ValueError(f"{flag} must not contain NUL bytes")
    if _has_control_chars(raw):
        raise ValueError(f"{flag} must not contain control characters")
    if raw.startswith("~") and not _is_current_user_tilde(raw):
        if os.name == "nt" or raw.startswith("~\\"):
            resolved = Path(raw)
            return Path.cwd() / resolved if str(resolved).startswith("~") else resolved
    if raw.startswith("~"):
        tilde_prefixes = tuple(f"~{sep}" for sep in _platform_separators())
        if (raw == "~" or raw.startswith(tilde_prefixes)) and not has_available_home():
            raise ValueError(
                f"Cannot resolve {flag}: home directory is unavailable or blank"
            )
        try:
            return Path(raw).expanduser()
        except RuntimeError as exc:
            raise ValueError(
                f"Cannot resolve {flag}: home directory is unavailable or blank"
            ) from exc
    resolved = Path(raw)
    if not resolved.is_absolute() and resolved.parts and resolved.parts[0].startswith("~"):
        return Path.cwd() / resolved
    return resolved


def validate_config_target(path: Path, raw: str | Path | None = None) -> None:
    """Reject directory targets, trailing separators, and non-directory ancestors."""
    if raw is not None and os.fsdecode(os.fspath(raw)).endswith(_platform_separators()):
        raise IsADirectoryError(f"config path is a directory: {raw}")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        for ancestor in path.parents:
            try:
                anc_st = os.lstat(ancestor)
            except FileNotFoundError:
                continue
            except NotADirectoryError as exc:
                raise ValueError(
                    f"config path has a non-directory ancestor: {ancestor}"
                ) from exc
            if not stat.S_ISDIR(anc_st.st_mode) and not (
                stat.S_ISLNK(anc_st.st_mode) and ancestor.is_dir()
            ):
                raise ValueError(
                    f"config path has a non-directory ancestor: {ancestor}"
                ) from None
            break
        return
    except NotADirectoryError as exc:
        raise ValueError(f"config path has a non-directory ancestor: {path}") from exc
    if stat.S_ISDIR(st.st_mode) or (stat.S_ISLNK(st.st_mode) and path.is_dir()):
        raise IsADirectoryError(f"config path is a directory: {path}")
