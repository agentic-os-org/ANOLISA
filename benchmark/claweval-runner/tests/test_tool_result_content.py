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

"""Tool responses keep all text evidence in conversation and dispatch records."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ce_runner.session_trace_converter import convert_session_to_trace


@pytest.mark.parametrize(
    ("content", "expected_blocks", "expected_body"),
    [
        (
            [
                {"type": "text", "text": "part one"},
                {"type": "text", "text": "part two"},
            ],
            [
                {"type": "text", "text": "part one"},
                {"type": "text", "text": "part two"},
            ],
            "part one\npart two",
        ),
        (
            [{"type": "text", "text": ""}, {"type": "text", "text": "later evidence"}],
            [{"type": "text", "text": ""}, {"type": "text", "text": "later evidence"}],
            "\nlater evidence",
        ),
        (
            [{"type": "text", "text": "only result"}],
            [{"type": "text", "text": "only result"}],
            "only result",
        ),
        ([], [{"type": "text", "text": ""}], ""),
    ],
)
def test_complete_ordered_text(
    tmp_path: Path,
    content: list[dict[str, Any]],
    expected_blocks: list[dict[str, str]],
    expected_body: str,
) -> None:
    converted = _convert(tmp_path, content)
    result = next(
        event["message"]["content"][0]
        for event in converted
        if event["type"] == "message"
        and event["message"]["content"][0]["type"] == "tool_result"
    )
    dispatch = next(event for event in converted if event["type"] == "tool_dispatch")
    assert result["content"] == expected_blocks
    assert dispatch["response_body"] == expected_body
    assert dispatch["response_status"] == 200


def test_error_response_retains_later_diagnostics(tmp_path: Path) -> None:
    converted = _convert(
        tmp_path,
        [
            {"type": "text", "text": "request failed"},
            {"type": "text", "text": "missing required account field"},
        ],
        is_error=True,
    )
    dispatch = next(event for event in converted if event["type"] == "tool_dispatch")
    assert dispatch["response_status"] == 500
    assert dispatch["response_body"] == "request failed\nmissing required account field"


@pytest.mark.parametrize("exec_command", [None, "mcporter call lookup account:42"])
def test_later_validation_error_still_records_http_status(
    tmp_path: Path, exec_command: str | None
) -> None:
    validation = {
        "detail": [
            {"type": "missing", "loc": ["body", "account"], "msg": "Field required"}
        ]
    }
    converted = _convert(
        tmp_path,
        [
            {"type": "text", "text": "service response follows"},
            {"type": "text", "text": json.dumps(validation)},
        ],
        exec_command=exec_command,
    )
    dispatches = [event for event in converted if event["type"] == "tool_dispatch"]
    assert len(dispatches) == (2 if exec_command else 1)
    assert all(dispatch["response_status"] == 422 for dispatch in dispatches)
    assert all("Field required" in dispatch["response_body"] for dispatch in dispatches)


@pytest.mark.parametrize("command", [None, "mcporter call lookup account:42"])
@pytest.mark.parametrize(
    ("body", "status", "decodes"),
    [
        ('{"items":[1,2,3]}', 200, 1),
        ('\n  {"detail":[{"type":"missing","loc":[],"msg":"required"}]}', 422, 1),
        ('[{"detail":[{"type":"missing","loc":[],"msg":"required"}]}]', 200, 0),
    ],
)
def test_dispatches_decode_only_possible_validation_objects_once(
    tmp_path: Path, command: str | None, body: str, status: int, decodes: int
) -> None:
    with patch.object(json, "loads", wraps=json.loads) as loads:
        converted = _convert(
            tmp_path, [{"type": "text", "text": body}], exec_command=command
        )

    dispatches = [event for event in converted if event["type"] == "tool_dispatch"]
    assert len(dispatches) == (2 if command else 1)
    assert all(event["response_status"] == status for event in dispatches)
    assert all(event["response_body"] == body for event in dispatches)
    assert sum(call.args[0] == body for call in loads.call_args_list) == decodes


@pytest.mark.parametrize(
    ("blocks", "statuses"),
    [
        (['{"detail":', '[{"type":"missing","loc":[],"msg":"required"}]}'], [422, 422]),
        (["progress", "  Error: lookup failed"], [200, 500]),
    ],
)
def test_virtual_dispatch_respects_joined_results(
    tmp_path: Path, blocks: list[str], statuses: list[int]
) -> None:
    converted = _convert(
        tmp_path,
        [{"type": "text", "text": block} for block in blocks],
        exec_command="mcporter call lookup account:42",
    )
    dispatches = [event for event in converted if event["type"] == "tool_dispatch"]
    assert [event["response_status"] for event in dispatches] == statuses
    assert all(event["response_body"] == "\n".join(blocks) for event in dispatches)


@pytest.mark.parametrize(
    ("name", "payload", "failed"),
    [
        ("ce-sb-T093__Bash", {"exit_code": -1, "stderr": "Timed out"}, True),
        ("ce-sb-T093__Bash", {"exit_code": -9, "stdout": ""}, True),
        ("ce-sb-T093__Bash", {"exit_code": 0, "stdout": "exit_code: -1"}, False),
        ("ce-sb-T093__Bash", {"exit_code": 1}, False),
        ("ce-sb-T093__Bash", {"exit_code": "-1"}, False),
        ("ce-sb-T093__Read", {"exit_code": -1}, False),
        ("ce-mock-T093__Bash", {"exit_code": -1}, False),
        ("Bash", {"exit_code": -1}, False),
        ("ce-sb-T093__Read", {"error": "File not found"}, True),
        ("ce-sb-T093__Edit", {"error": "No matching text"}, True),
        ("ce-sb-T093__Read", {"content": '{"error":"file data"}'}, False),
        ("ce-sb-T093__Read", {"error": ""}, False),
        ("ce-sb-T093__Read", {"error": {"field": "value"}}, False),
        ("ce-mock-T093__lookup", {"error": "domain data"}, False),
        ("lookup", {"error": "domain data"}, False),
    ],
)
def test_sandbox_operation_error_in_normal_mcp_reply(
    tmp_path: Path, name: str, payload: dict[str, Any], failed: bool
) -> None:
    body = json.dumps(payload)
    content = [{"type": "text", "text": body}]
    with patch.object(json, "loads", wraps=json.loads) as loads:
        events = _convert(tmp_path, content, tool_name=name)

    result = next(
        event["message"]["content"][0]
        for event in events
        if event["type"] == "message" and event["message"]["role"] == "user"
    )
    dispatch = next(event for event in events if event["type"] == "tool_dispatch")
    assert result["is_error"] is failed
    assert result["content"] == content
    assert dispatch["response_status"] == (500 if failed else 200)
    assert dispatch["response_body"] == body
    assert sum(call.args[0] == body for call in loads.call_args_list) == 1


@pytest.mark.parametrize(
    ("name", "blocks", "status"),
    [
        ("ce-sb-T093__Bash", ["command output", '{"exit_code":-1}'], 500),
        ("ce-sb-T093__Bash", ['{"exit_code":-9}', "interrupted"], 500),
        ("ce-sb-T093__Read", ["response follows", '{"error":"missing file"}'], 500),
        ("ce-sb-T093__Bash", ['{"exit_code":', "-1}"], 500),
        ("ce-sb-T093__Bash", ["command output", '{"exit_code":1}'], 200),
        ("ce-sb-T093__Read", ['{"content":', '{"error":"data"}', "}"], 200),
        ("ce-sb-T093__Read", ["[", '{"error":"data"}', "]"], 200),
        ("ce-mock-T093__lookup", ["response follows", '{"error":"data"}'], 200),
        (
            "ce-sb-T093__Read",
            ['{"error":"missing"}', '{"detail":[{"type":"x","loc":[],"msg":"y"}]}'],
            422,
        ),
    ],
)
def test_multipart_sandbox_status(
    tmp_path: Path, name: str, blocks: list[str], status: int
) -> None:
    content = [{"type": "text", "text": text} for text in blocks]
    events = _convert(tmp_path, content, tool_name=name)
    dispatch = next(event for event in events if event["type"] == "tool_dispatch")
    result = next(
        event["message"]["content"][0]
        for event in events
        if event["type"] == "message" and event["message"]["role"] == "user"
    )
    assert dispatch["response_status"] == status
    assert dispatch["response_body"] == "\n".join(blocks)
    assert result["is_error"] is (status == 500)
    assert result["content"] == content


def test_sandbox_validation_status_preserves_explicit_tool_error(
    tmp_path: Path,
) -> None:
    body = '{"detail":[{"type":"missing","loc":[],"msg":"required"}]}'
    events = _convert(
        tmp_path,
        [{"type": "text", "text": body}],
        is_error=True,
        tool_name="ce-sb-T093__Read",
    )
    result = next(
        event["message"]["content"][0]
        for event in events
        if event["type"] == "message" and event["message"]["role"] == "user"
    )
    dispatch = next(event for event in events if event["type"] == "tool_dispatch")
    assert result["is_error"] is True
    assert dispatch["response_status"] == 422


def _convert(
    tmp_path: Path,
    content: list[dict[str, Any]],
    is_error: bool = False,
    exec_command: str | None = None,
    tool_name: str = "lookup",
) -> list[dict[str, Any]]:
    session = tmp_path / "session.jsonl"
    events = [
        {
            "type": "message",
            "timestamp": "2026-01-01T10:00:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "toolCall",
                        "id": "call-1",
                        "name": "exec" if exec_command else tool_name,
                        "arguments": {"command": exec_command} if exec_command else {},
                    }
                ],
            },
        },
        {
            "type": "message",
            "timestamp": "2026-01-01T10:00:01Z",
            "message": {
                "role": "toolResult",
                "toolCallId": "call-1",
                "toolName": tool_name,
                "isError": is_error,
                "content": content,
            },
        },
    ]
    session.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    output = tmp_path / "trace.jsonl"
    convert_session_to_trace(
        str(session),
        {"task_id": "T001", "tools": [{"name": tool_name}]},
        str(output),
        preloaded_audit_data={},
    )
    return [
        json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()
    ]
