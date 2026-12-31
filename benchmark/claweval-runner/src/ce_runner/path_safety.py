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
"""Shared Windows path-component checks for ClawEval path validators."""

from __future__ import annotations

import os
from pathlib import PurePosixPath, PureWindowsPath

_WINDOWS_RESERVED_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)


_WINDOWS_INVALID_CHARS = frozenset('<>"|?*')


def _final_component(raw: str) -> str:
    path = PureWindowsPath(raw) if os.name == "nt" else PurePosixPath(raw)
    return path.name


def _has_drive_prefix(component: str) -> bool:
    if len(component) < 2:
        return False
    if not component[0].isalpha():
        return False
    return component[1] == ":"


def _windows_reserved_stem(component: str) -> str:
    candidate = component
    if _has_drive_prefix(candidate):
        candidate = candidate[2:]
    if ":" in candidate:
        candidate = candidate.split(":", 1)[0]
    if "." in candidate:
        candidate = candidate.split(".", 1)[0]
    return candidate.rstrip(" .")


def _has_forbidden_windows_chars(component: str) -> bool:
    for character in component:
        if ord(character) < 0x20 or ord(character) == 0x7F:
            return True
        if character in _WINDOWS_INVALID_CHARS:
            return True
    return False


def _invalid_windows_component(raw: str) -> bool:
    component = _final_component(raw)
    if not component or component in {".", ".."}:
        return False
    if component.endswith("."):
        return True
    if _has_forbidden_windows_chars(component):
        return True
    if ":" in component and not _has_drive_prefix(component):
        return True
    return _windows_reserved_stem(component).upper() in _WINDOWS_RESERVED_DEVICE_NAMES


def validate_windows_path_component(raw: str, *, label: str) -> None:
    """Reject a final component naming a Windows device or ending with a dot."""
    if _invalid_windows_component(raw):
        raise ValueError(
            f"{label} must not name a Windows reserved device or end with a trailing dot: {raw}"
        )
