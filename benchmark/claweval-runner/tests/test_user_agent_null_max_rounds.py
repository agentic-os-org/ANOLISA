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

import json
from pathlib import Path
from unittest.mock import patch

import yaml

from ce_runner import agent, session_trace_converter


def test_run_agent_with_user_agent_defaults_null_max_rounds(tmp_path: Path) -> None:
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text(
        yaml.safe_dump(
            {
                "task_id": "t1",
                "user_agent": {"enabled": True, "persona": None, "max_rounds": None},
            }
        ),
        encoding="utf-8",
    )
    session_file = tmp_path / "sess.jsonl"
    session_file.write_text("", encoding="utf-8")

    import itertools
    counter = itertools.count()
    with (
        patch.object(agent, "run_agent", return_value=str(session_file)),
        patch.object(agent, "_get_last_assistant_has_tool_calls", return_value=False),
        patch.object(
            agent,
            "_build_conversation_for_user_agent",
            side_effect=lambda _sf: f"turn-{next(counter)}",
        ),
        patch.object(agent, "_call_user_agent_llm", return_value="[DONE]"),
        patch.object(agent, "_run_agent_continue", return_value=str(session_file)),
    ):
        out = agent.run_agent_with_user_agent(
            "sess-1", str(task_yaml), timeout=10, ua_config={"api_key": "k"}
        )
    assert out == str(session_file)


def test_convert_session_to_trace_defaults_null_max_rounds(tmp_path: Path) -> None:
    task = {
        "task_id": "t1",
        "user_agent": {"enabled": True, "max_rounds": None},
    }
    session_file = tmp_path / "sess.jsonl"
    session_file.write_text(
        json.dumps(
            {
                "type": "session",
                "id": "s1",
                "timestamp": "2026-12-30T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    trace_file = tmp_path / "trace.jsonl"

    result = session_trace_converter.convert_session_to_trace(
        str(session_file),
        task,
        str(trace_file),
        user_agent_rounds=2,
    )
    assert trace_file.is_file()
    assert isinstance(result, dict)
