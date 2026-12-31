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

_WINDOWS_RESERVED_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)


def _final_component(raw: str) -> str:
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        raw = raw[2:]
    trimmed = raw.rstrip("/\\")
    if not trimmed:
        return ""
    return trimmed.replace("\\", "/").rsplit("/", 1)[-1]


def _invalid_windows_component(raw: str) -> bool:
    component = _final_component(raw)
    if not component or component in {".", ".."}:
        return False
    if component.endswith("."):
        return True
    return component.split(".", 1)[0].upper() in _WINDOWS_RESERVED_DEVICE_NAMES


def validate_windows_path_component(raw: str, *, label: str) -> None:
    """Reject a final component naming a Windows device or ending with a dot."""
    if _invalid_windows_component(raw):
        raise ValueError(
            f"{label} must not name a Windows reserved device or end with a trailing dot: {raw}"
        )
