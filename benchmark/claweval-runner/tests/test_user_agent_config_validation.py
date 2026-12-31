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

from __future__ import annotations

import itertools
import json
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from ce_runner import agent, session_trace_converter
from ce_runner.user_agent_config import (
    DEFAULT_MAX_ROUNDS,
    UserAgentSettings,
    load_user_agent_settings,
    user_agent_dialogue_enabled,
)

@pytest.mark.parametrize("user_agent_value", [None, "enabled", ["bad"], True, 123])
def test_load_user_agent_settings_ignores_non_mapping_values(
    user_agent_value: object,
) -> None:
    assert load_user_agent_settings(
        {"user_agent": user_agent_value}
    ) == UserAgentSettings()
    assert load_user_agent_settings(None) == UserAgentSettings()
    assert load_user_agent_settings({}) == UserAgentSettings()

@pytest.mark.parametrize(
    ("enabled_value", "expected_enabled"),
    [(True, True), (False, False), (None, False), ("false", False),
     ("true", False), (1, False), (0, False), ([], False), ({}, False)],
)
def test_load_user_agent_settings_requires_boolean_enabled(
    enabled_value: object, expected_enabled: bool
) -> None:
    settings = load_user_agent_settings(
        {"user_agent": {"enabled": enabled_value, "max_rounds": 2}}
    )
    assert settings.enabled is expected_enabled
    assert settings.max_rounds == 2

@pytest.mark.parametrize(
    ("persona_value", "expected_persona"),
    [("terse", "terse"), ("", ""), (None, ""), (123, ""), (["terse"], ""),
     ({"name": "terse"}, ""), (True, "")],
)
def test_load_user_agent_settings_requires_string_persona(
    persona_value: object, expected_persona: str
) -> None:
    settings = load_user_agent_settings(
        {"user_agent": {"enabled": True, "persona": persona_value}}
    )
    assert settings.persona == expected_persona

@pytest.mark.parametrize(
    "bad_max_rounds", ["2", 2.5, True, False, -1, "abc", [], {}]
)
def test_load_user_agent_settings_defaults_invalid_max_rounds(
    bad_max_rounds: object,
) -> None:
    settings = load_user_agent_settings(
        {"user_agent": {"enabled": True, "max_rounds": bad_max_rounds}}
    )
    assert settings.max_rounds == DEFAULT_MAX_ROUNDS

@pytest.mark.parametrize("max_rounds", [0, 1, 5, 20])
def test_load_user_agent_settings_keeps_valid_max_rounds(max_rounds: int) -> None:
    settings = load_user_agent_settings(
        {"user_agent": {"enabled": True, "max_rounds": max_rounds}}
    )
    assert settings.max_rounds == max_rounds

@pytest.mark.parametrize(
    ("enabled", "ua_config", "expected"),
    [(True, {"api_key": "k"}, True), (False, {"api_key": "k"}, False),
     (True, {}, False), (True, None, False), (True, {"api_key": ""}, False),
     (True, "api-key", False), (True, {"api_key": None}, False)],
)
def test_user_agent_dialogue_enabled_requires_flag_and_api_key(
    enabled: bool, ua_config: object, expected: bool
) -> None:
    settings = UserAgentSettings(enabled=enabled)
    assert user_agent_dialogue_enabled(settings, ua_config) is expected

def _write_agent_task(tmp_path: Path, max_rounds: object) -> tuple[Path, Path]:
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text(
        yaml.safe_dump(
            {"task_id": "t1", "user_agent": {"enabled": True, "persona": None,
                                             "max_rounds": max_rounds}}
        ),
        encoding="utf-8",
    )
    session_file = tmp_path / "sess.jsonl"
    session_file.write_text("", encoding="utf-8")
    return task_yaml, session_file

@contextmanager
def _agent_context(session_file: Path, logs: list[str], **llm_kwargs):
    counter = itertools.count()
    with (
        patch.object(agent, "run_agent", return_value=str(session_file)),
        patch.object(agent, "_get_last_assistant_has_tool_calls", return_value=False),
        patch.object(agent, "_build_conversation_for_user_agent",
                     side_effect=lambda _sf: f"turn-{next(counter)}"),
        patch.object(agent, "last_agent_error", return_value=None),
        patch.object(agent, "_run_agent_continue", return_value=str(session_file)),
        patch.object(agent, "log", side_effect=logs.append),
        patch.object(agent, "_call_user_agent_llm", **llm_kwargs) as call_llm,
    ):
        yield call_llm

@pytest.mark.parametrize("bad_max_rounds", ["2", 2.5, True, -1, "abc"])
def test_run_agent_with_user_agent_defaults_invalid_max_rounds(
    tmp_path: Path, bad_max_rounds: object
) -> None:
    task_yaml, session_file = _write_agent_task(tmp_path, bad_max_rounds)
    logs: list[str] = []
    with _agent_context(session_file, logs, return_value=None) as call_llm:
        out = agent.run_agent_with_user_agent(
            "sess-1", str(task_yaml), timeout=10, ua_config={"api_key": "k"}
        )
    assert out == str(session_file)
    assert call_llm.call_count == 1
    assert any(f"max_rounds={DEFAULT_MAX_ROUNDS}" in line for line in logs)

def test_run_agent_with_user_agent_respects_valid_max_rounds(
    tmp_path: Path,
) -> None:
    task_yaml, session_file = _write_agent_task(tmp_path, 2)
    logs: list[str] = []
    with _agent_context(
        session_file, logs, side_effect=["first", "second"]
    ) as call_llm:
        out = agent.run_agent_with_user_agent(
            "sess-1", str(task_yaml), timeout=10, ua_config={"api_key": "k"}
        )
    assert out == str(session_file)
    assert call_llm.call_count == 2
    assert any("max_rounds=2" in line for line in logs)

def test_run_agent_with_user_agent_zero_rounds_skips_dialogue(
    tmp_path: Path,
) -> None:
    task_yaml, session_file = _write_agent_task(tmp_path, 0)
    with _agent_context(session_file, [], return_value=None) as call_llm:
        out = agent.run_agent_with_user_agent(
            "sess-1", str(task_yaml), timeout=10, ua_config={"api_key": "k"}
        )
    assert out == str(session_file)
    call_llm.assert_not_called()

def _trace_end(tmp_path: Path, user_agent: object, *,
               user_agent_rounds: int | None = None,
               user_agent_done: bool = False) -> dict:
    session_file = tmp_path / "sess.jsonl"
    session_file.write_text(
        json.dumps({"type": "session", "id": "s1",
                    "timestamp": "2026-12-30T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    trace_file = tmp_path / "trace.jsonl"
    session_trace_converter.convert_session_to_trace(
        str(session_file),
        {"task_id": "t1", "user_agent": user_agent},
        str(trace_file),
        user_agent_rounds=user_agent_rounds,
        user_agent_done=user_agent_done,
    )
    return [json.loads(line) for line in trace_file.read_text().splitlines()][-1]

@pytest.mark.parametrize("bad_max_rounds", ["2", 2.5, True, -1])
def test_convert_session_to_trace_defaults_invalid_max_rounds(
    tmp_path: Path, bad_max_rounds: object
) -> None:
    end = _trace_end(
        tmp_path, {"enabled": True, "max_rounds": bad_max_rounds},
        user_agent_rounds=1,
    )
    assert end["user_agent_max_rounds"] == DEFAULT_MAX_ROUNDS
    assert end["user_agent_rounds"] == 1
    assert end["user_agent_done"] is False

@pytest.mark.parametrize("enabled_value", ["false", "true", 1, 0, None])
def test_convert_session_to_trace_requires_boolean_enabled(
    tmp_path: Path, enabled_value: object
) -> None:
    end = _trace_end(
        tmp_path, {"enabled": enabled_value, "max_rounds": 8},
        user_agent_done=True,
    )
    assert end["user_agent_max_rounds"] == 0
    assert end["user_agent_rounds"] == 0
    assert end["user_agent_done"] is False

def test_convert_session_to_trace_keeps_valid_rounds(tmp_path: Path) -> None:
    end = _trace_end(
        tmp_path, {"enabled": True, "max_rounds": 2},
        user_agent_rounds=2, user_agent_done=True,
    )
    assert end["user_agent_max_rounds"] == 2
    assert end["user_agent_rounds"] == 2
    assert end["user_agent_done"] is True
