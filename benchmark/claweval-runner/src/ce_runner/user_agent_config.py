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

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_MAX_ROUNDS = 8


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
        persona=raw_persona if isinstance(raw_persona, str) else "",
        max_rounds=_parse_max_rounds(section.get("max_rounds")),
    )


def user_agent_dialogue_enabled(
    settings: UserAgentSettings,
    ua_config: Mapping[str, Any] | None,
) -> bool:
    """Return whether a task should run the multi-round UserAgent dialogue."""
    return bool(
        settings.enabled
        and isinstance(ua_config, Mapping)
        and ua_config.get("api_key")
    )
