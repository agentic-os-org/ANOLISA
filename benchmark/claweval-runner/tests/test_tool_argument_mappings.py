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

"""Tool parameter normalization must produce mappings for all representations."""

import json
from pathlib import Path
from typing import Any

import pytest
from ce_runner.session_trace_converter import (
    convert_session_to_trace,
    parse_openclaw_arguments,
)


@pytest.mark.parametrize("value", [None, [], 42, True, "text"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_non_object_json_becomes_empty_parameters(value: Any, wrapped: bool) -> None:
    encoded = json.dumps(value)
    arguments = {"kwargs": encoded} if wrapped else encoded
    assert parse_openclaw_arguments(arguments) == {}


@pytest.mark.parametrize("wrapper_value_is_json", [False, True])
def test_stringified_kwargs_wrapper_keeps_actual_parameters(
    wrapper_value_is_json: bool,
) -> None:
    parameters = {"command": "echo hello", "nested": {"items": [1, None, "two"]}}
    wrapper_value = json.dumps(parameters) if wrapper_value_is_json else parameters
    arguments = json.dumps({"kwargs": wrapper_value})
    assert parse_openclaw_arguments(arguments) == parameters


@pytest.mark.parametrize("arguments", ["not json", {"kwargs": "not json"}, None, 1, []])
def test_existing_invalid_argument_fallback(arguments: Any) -> None:
    assert parse_openclaw_arguments(arguments) == {}


@pytest.mark.parametrize(
    ("arguments", "request_body", "parse_error"),
    [
        ("null", {}, "not_object"),
        ("[1, 2]", {}, "not_object"),
        ("true", {}, "not_object"),
        ({"kwargs": "[1]"}, {}, "not_object"),
        ({"kwargs": [1]}, {}, "not_object"),
        (42, {}, "not_object"),
        ("not json - fixture only", {}, "invalid_json"),
        ({"kwargs": "not json - fixture only"}, {}, "invalid_json"),
        ({}, {}, None),
        ('{"kwargs":"{}"}', {}, None),
        (
            '{"kwargs":{"nested":{"items":[1,null]}}}',
            {"nested": {"items": [1, None]}},
            None,
        ),
    ],
)
@pytest.mark.parametrize("answered", [False, True])
def test_exec_dispatch_distinguishes_unreadable_arguments_from_empty_parameters(
    tmp_path: Path,
    arguments: Any,
    request_body: dict[str, Any],
    parse_error: str | None,
    answered: bool,
) -> None:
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
                        "id": "exec-1",
                        "name": "exec",
                        "arguments": arguments,
                    }
                ],
            },
        },
        {
            "type": "message",
            "timestamp": "2026-01-01T10:00:01Z",
            "message": {
                "role": "toolResult",
                "toolCallId": "exec-1",
                "toolName": "exec",
                "content": [{"type": "text", "text": "no command"}],
            },
        },
    ]
    if not answered:
        events.pop()
    session.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    output = tmp_path / "trace.jsonl"

    metadata = convert_session_to_trace(
        str(session), {"task_id": "T001"}, str(output), preloaded_audit_data={}
    )

    trace = output.read_text(encoding="utf-8")
    assert "not json - fixture only" not in trace
    converted = [json.loads(line) for line in trace.splitlines()]
    dispatch = next(event for event in converted if event["type"] == "tool_dispatch")
    assert dispatch["request_body"] == request_body
    if parse_error is None:
        assert "request_parse_error" not in dispatch
    else:
        assert dispatch["request_parse_error"] == parse_error
    assert dispatch["response_status"] == (200 if answered else 500)
    if answered:
        assert dispatch["response_body"] == "no command"
    assert metadata["tool_dispatches"] == 1
    assert converted[-1]["type"] == "trace_end"
