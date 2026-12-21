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

"""Native MCP dispatches retain the bridge's HTTP outcome."""

import json

import pytest

from ce_runner.session_trace_converter import convert_session_to_trace


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (429, {"error": "rate_limit_exceeded"}),
        (500, {"error": "internal_server_error"}),
        (500, {"error": "Call failed: connection refused"}),
        (200, {"error": "Message not found"}),
    ],
)
def test_native_dispatch_uses_audit_status_and_preserves_text(
    tmp_path, status: int, body: dict
) -> None:
    session = tmp_path / "session.jsonl"
    response_text = json.dumps(body)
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
                        "name": "read_message",
                        "arguments": {"message_id": "m1"},
                    }
                ],
            },
        },
        {
            "type": "message",
            "timestamp": "2026-01-01T10:00:01Z",
            "message": {
                "role": "toolResult",
                "toolName": "read_message",
                "toolCallId": "call-1",
                "isError": False,
                "content": [{"type": "text", "text": response_text}],
            },
        },
    ]
    session.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    output = tmp_path / "trace.jsonl"
    audit_data = {
        "gmail": {
            "calls": [
                {
                    "endpoint": "/gmail/messages/get",
                    "tool": "read_message",
                    "request_body": {"message_id": "m1"},
                    "response_body": body,
                    "status": status,
                    "timestamp": "2026-01-01T10:00:01+00:00",
                }
            ]
        }
    }

    convert_session_to_trace(
        str(session),
        {"task_id": "T001", "tools": [{"name": "read_message"}]},
        str(output),
        preloaded_audit_data=audit_data,
    )
    converted = [json.loads(line) for line in output.read_text().splitlines() if line]
    dispatch = next(event for event in converted if event["type"] == "tool_dispatch")
    result = next(
        block
        for event in converted
        if event["type"] == "message"
        for block in event["message"]["content"]
        if block["type"] == "tool_result"
    )

    assert dispatch["response_status"] == status
    assert dispatch["response_body"] == response_text
    assert result["content"] == [{"type": "text", "text": response_text}]
