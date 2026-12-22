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

"""Interrupted tool attempts remain visible alongside completed dispatches."""

import json
from pathlib import Path
from typing import Any

import pytest

from ce_runner.session_trace_converter import convert_session_to_trace


@pytest.mark.parametrize("is_exec", [False, True])
def test_unanswered_call_is_recorded_as_failed(tmp_path: Path, is_exec: bool) -> None:
    call = {
        "type": "toolCall",
        "id": "pending-1",
        "name": "exec" if is_exec else "lookup",
        "arguments": {"command": "mcporter call lookup account:42"}
        if is_exec
        else {"account": 42},
    }
    events, metadata = _convert(tmp_path, [_message("assistant", [call], 0)])
    dispatches = [event for event in events if event["type"] == "tool_dispatch"]
    assert len(dispatches) == (2 if is_exec else 1)
    assert metadata["tool_dispatches"] == len(dispatches)
    assert all(event["response_status"] == 500 for event in dispatches)
    assert all(event["response_body"] == "" for event in dispatches)
    assert all(
        event["timestamp"] == "2026-01-01T10:00:00+00:00" for event in dispatches
    )
    assert events[-1]["total_turns"] == 1


def test_mixed_calls_preserve_completed_result_and_pending_failure(
    tmp_path: Path,
) -> None:
    calls = [
        {
            "type": "toolCall",
            "id": name,
            "name": "lookup",
            "arguments": {"account": index},
        }
        for index, name in enumerate(["completed", "pending-a", "pending-b"])
    ]
    result = _message("toolResult", [{"type": "text", "text": "found"}], 1)
    result["message"]["toolCallId"] = "completed"
    events, metadata = _convert(tmp_path, [_message("assistant", calls, 0), result])
    dispatches = {
        event["tool_use_id"]: event
        for event in events
        if event["type"] == "tool_dispatch"
    }
    assert set(dispatches) == {"completed", "pending-a", "pending-b"}
    assert dispatches["completed"]["response_status"] == 200
    assert dispatches["completed"]["response_body"] == "found"
    assert dispatches["pending-a"]["response_status"] == 500
    assert dispatches["pending-b"]["request_body"] == {"account": 2}
    assert metadata["tool_dispatches"] == 3


def test_pending_dispatch_uses_call_position_before_later_final_answer(
    tmp_path: Path,
) -> None:
    call = {"type": "toolCall", "id": "pending", "name": "lookup", "arguments": {}}
    events, _ = _convert(
        tmp_path,
        [
            _message("assistant", [call], 0),
            _message("assistant", [{"type": "text", "text": "Final answer"}], 2),
        ],
    )
    body = [event for event in events if event["type"] in {"message", "tool_dispatch"}]
    assert [event["type"] for event in body] == ["message", "tool_dispatch", "message"]
    assert events[-1]["final_text"] == "Final answer"


def test_completed_call_is_not_emitted_again_at_session_end(tmp_path: Path) -> None:
    call = {"type": "toolCall", "id": "completed", "name": "lookup", "arguments": {}}
    result = _message("toolResult", [{"type": "text", "text": "found"}], 1)
    result["message"]["toolCallId"] = "completed"
    events, metadata = _convert(tmp_path, [_message("assistant", [call], 0), result])
    dispatches = [event for event in events if event["type"] == "tool_dispatch"]
    assert len(dispatches) == metadata["tool_dispatches"] == 1
    assert dispatches[0]["response_status"] == 200


@pytest.mark.parametrize("is_exec", [False, True])
@pytest.mark.parametrize("is_error", [False, True])
def test_result_stored_before_call_keeps_its_body_and_status(
    tmp_path: Path, is_exec: bool, is_error: bool
) -> None:
    call = {
        "type": "toolCall",
        "id": "read",
        "name": "exec" if is_exec else "lookup",
        "arguments": {"command": "mcporter call lookup account:42"} if is_exec else {},
    }
    request = _message("assistant", [call], 0)
    result = _message("toolResult", [{"type": "text", "text": "reply"}], 1)
    result["message"].update(toolCallId="read", isError=is_error)
    # Lexical order reverses this pair and microsecond precision ties it.
    request["timestamp"] = "2026-01-01T10:00:00.0000001Z"
    result.pop("timestamp")
    result["message"]["timestamp"] = "2026-01-01T05:00:00.0000002-05:00"

    events, metadata = _convert(tmp_path, [result, request])
    dispatches = [e for e in events if e["type"] == "tool_dispatch"]
    assert len(dispatches) == metadata["tool_dispatches"] == (2 if is_exec else 1)
    assert all(d["response_body"] == "reply" for d in dispatches)
    assert all(d["response_status"] == (500 if is_error else 200) for d in dispatches)
    assert [e["message"]["role"] for e in events if e["type"] == "message"] == [
        "assistant",
        "user",
    ]


@pytest.mark.parametrize("when", ["2026-01-01T10:00:00Z", "2026-01-01T10:00:01Z", ""])
def test_earlier_or_undated_orphan_cannot_answer_a_later_call(
    tmp_path: Path, when: str
) -> None:
    result = _message("toolResult", [{"type": "text", "text": "old"}], 0)
    result["timestamp"] = when
    result["message"]["toolCallId"] = "same"
    call = {"type": "toolCall", "id": "same", "name": "lookup", "arguments": {}}
    events, _ = _convert(tmp_path, [result, _message("assistant", [call], 1)])
    (dispatch,) = [event for event in events if event["type"] == "tool_dispatch"]
    assert dispatch["response_status"] == 500
    assert dispatch["response_body"] == ""


def test_reordered_parallel_results_remain_bound_to_their_calls(tmp_path: Path) -> None:
    calls = [
        {"type": "toolCall", "id": key, "name": "lookup", "arguments": {}}
        for key in ("first", "second", "missing")
    ]
    replies = []
    for key in ("second", "first"):
        reply = _message("toolResult", [{"type": "text", "text": key}], 2)
        reply["message"].update(toolCallId=key, isError=key == "first")
        replies.append(reply)
    events, meta = _convert(tmp_path, [*replies, _message("assistant", calls, 1)])
    assert meta["tool_dispatches"] == 3
    assert {
        e["tool_use_id"]: (e["response_status"], e["response_body"])
        for e in events
        if e["type"] == "tool_dispatch"
    } == {"first": (500, "first"), "second": (200, "second"), "missing": (500, "")}


def test_orphan_cannot_displace_an_existing_match(tmp_path: Path) -> None:
    orphan = _message("toolResult", [{"type": "text", "text": "old"}], 3)
    result = _message("toolResult", [{"type": "text", "text": "actual"}], 2)
    orphan["message"]["toolCallId"] = result["message"]["toolCallId"] = "read"
    call = {"type": "toolCall", "id": "read", "name": "lookup", "arguments": {}}
    events, _ = _convert(tmp_path, [orphan, _message("assistant", [call], 1), result])
    (dispatch,) = [event for event in events if event["type"] == "tool_dispatch"]
    assert dispatch["response_body"] == "actual"


def _message(role: str, content: list[dict[str, Any]], second: int) -> dict[str, Any]:
    return {
        "type": "message",
        "timestamp": f"2026-01-01T10:00:0{second}Z",
        "message": {"role": role, "content": content},
    }


def _convert(
    tmp_path: Path, events: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    session = tmp_path / "session.jsonl"
    session.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    output = tmp_path / "trace.jsonl"
    task = {"task_id": "T001", "tools": [{"name": "lookup"}]}
    metadata = convert_session_to_trace(
        str(session), task, str(output), preloaded_audit_data={}
    )
    return [
        json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()
    ], metadata
