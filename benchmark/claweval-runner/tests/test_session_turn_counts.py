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

"""Verify turn counts for converted OpenClaw conversations."""

import json
from pathlib import Path

import pytest
from ce_runner.session_trace_converter import convert_session_to_trace


@pytest.mark.parametrize(
    ("with_tools", "with_final_answer", "expected_turns"),
    [
        pytest.param(False, False, 0, id="prompt-only"),
        pytest.param(False, True, 1, id="plain-answer"),
        pytest.param(True, False, 1, id="two-tools-in-one-response"),
        pytest.param(True, True, 2, id="tools-then-final-answer"),
    ],
)
def test_converted_turn_counts(
    tmp_path: Path, with_tools: bool, with_final_answer: bool, expected_turns: int
) -> None:
    messages = [{"role": "user", "content": [{"type": "text", "text": "Question"}]}]
    if with_tools:
        calls = [
            {"type": "toolCall", "id": call_id, "name": "lookup", "arguments": {}}
            for call_id in ("call-1", "call-2")
        ]
        messages.append({"role": "assistant", "content": calls})
        messages.extend(
            {
                "role": "toolResult",
                "toolName": call["name"],
                "toolCallId": call["id"],
                "content": [{"type": "text", "text": "Found"}],
            }
            for call in calls
        )
    if with_final_answer:
        messages.append({"role": "assistant", "content": [{"type": "text", "text": "Answer"}]})

    session = tmp_path / "session.jsonl"
    session.write_text(
        "\n".join(
            json.dumps(
                {
                    "type": "message",
                    "timestamp": f"2026-01-15T10:00:{i:02d}Z",
                    "message": message,
                }
            )
            for i, message in enumerate(messages)
        )
        + "\n",
        encoding="utf-8",
    )
    trace = tmp_path / "trace.jsonl"

    result = convert_session_to_trace(str(session), {"task_id": "T001"}, str(trace))

    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    trace_end = events[-1]
    assert trace_end["type"] == "trace_end"
    assert trace_end["total_turns"] == expected_turns
    assert trace_end["scores"]["efficiency_turns"] == expected_turns
    assert result["turns"] == expected_turns
    assert result["tool_dispatches"] == (2 if with_tools else 0)
