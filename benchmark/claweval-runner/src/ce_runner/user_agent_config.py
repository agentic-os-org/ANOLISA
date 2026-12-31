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

"""Normalize ``task.yaml`` ``user_agent`` settings for every runner."""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_MAX_ROUNDS = 8


def _has_forbidden_persona_char(value: str) -> bool:
    for character in value:
        codepoint = ord(character)
        if 0xD800 <= codepoint <= 0xDFFF:
            return True
        if character in (chr(9), chr(10), chr(13)):
            continue
        if codepoint < 0x20 or 0x7F <= codepoint <= 0x9F:
            return True
        if unicodedata.category(character) in {"Cc", "Cf", "Cs", "Zl", "Zp"}:
            return True
    return False


def _normalize_persona(value: object) -> str:
    if not isinstance(value, str):
        return ""
    if _has_forbidden_persona_char(value):
        return ""
    return value


def _valid_api_key(value: object) -> bool:
    if not isinstance(value, str):
        return False
    if not value.strip():
        return False
    for character in value:
        if unicodedata.category(character) in {"Cc", "Cf", "Cs", "Zl", "Zp"}:
            return False
    return True


@dataclass(frozen=True)
class UserAgentSettings:
    enabled: bool = False
    persona: str = ""
    max_rounds: int = DEFAULT_MAX_ROUNDS


def _parse_max_rounds(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return DEFAULT_MAX_ROUNDS
    return value


def load_user_agent_settings(task: Mapping[str, Any] | None) -> UserAgentSettings:
    """Normalize ``task.yaml`` ``user_agent`` values, falling back to defaults."""
    raw = task.get("user_agent") if isinstance(task, Mapping) else None
    section = raw if isinstance(raw, Mapping) else {}
    raw_persona = section.get("persona")
    return UserAgentSettings(
        enabled=section.get("enabled") is True,
        persona=_normalize_persona(raw_persona),
        max_rounds=_parse_max_rounds(section.get("max_rounds")),
    )


def user_agent_dialogue_enabled(
    settings: UserAgentSettings,
    ua_config: Mapping[str, Any] | None,
) -> bool:
    """Return whether a task should run the multi-round UserAgent dialogue."""
    if not settings.enabled:
        return False
    if not isinstance(ua_config, Mapping):
        return False
    return _valid_api_key(ua_config.get("api_key"))
