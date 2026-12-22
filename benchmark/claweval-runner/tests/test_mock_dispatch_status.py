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

"""Native MCP service failures must reach the ClawEval grader."""

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult

from ce_runner import mcp_mock_services
from ce_runner.session_trace_converter import convert_session_to_trace


def _dispatch(tmp_path: Path, text: str, details: dict) -> dict:
    name = "ce-mock-T001__lookup"
    call = {"type": "toolCall", "id": "1", "name": name, "arguments": {}}
    messages = [
        {"role": "assistant", "content": [call]},
        {
            "role": "toolResult",
            "toolCallId": "1",
            "toolName": name,
            # OpenClaw can keep the MCP error in details alone.
            "isError": False,
            "details": details,
            "content": [{"type": "text", "text": text}],
        },
    ]
    session = tmp_path / "session.jsonl"
    session.write_text(
        "".join(json.dumps({"type": "message", "message": m}) + "\n" for m in messages),
        encoding="utf-8",
    )
    trace = tmp_path / "trace.jsonl"
    task = {"task_id": "T001", "tools": [{"name": "lookup"}]}
    convert_session_to_trace(str(session), task, str(trace), preloaded_audit_data={})
    events = map(json.loads, trace.read_text(encoding="utf-8").splitlines())
    return next(event for event in events if event["type"] == "tool_dispatch")


@pytest.mark.parametrize("status", [429, 500, None, 200])
def test_native_mock_dispatch(tmp_path: Path, status: int | None) -> None:
    task = tmp_path / "task.yaml"
    task.write_text(
        "task_id: T001\ntools: [{name: lookup}]\n"
        "tool_endpoints: [{tool_name: lookup, url: 'http://localhost/lookup'}]\n",
        encoding="utf-8",
    )

    async def request(*args: object, **kwargs: object) -> httpx.Response:
        if status is None:
            raise httpx.ConnectError("offline")
        return httpx.Response(status, json={"error": "unavailable"})

    args = ["mock", "--task-yaml", str(task), "--mcp-only", "--no-start-services"]
    with (
        patch.object(sys, "argv", args),
        patch.object(FastMCP, "run", autospec=True) as run,
    ):
        mcp_mock_services.main()
    server = run.call_args.args[0]
    with patch.object(httpx.AsyncClient, "request", request):
        result = asyncio.run(server.call_tool("lookup", {}))

    details = {"mcpServer": "ce-mock-T001", "mcpTool": "lookup"}
    if status == 200:
        text = result[0].text
    else:
        assert isinstance(result, CallToolResult) and result.isError
        text = result.content[0].text
        details.update(status="error", structuredContent=result.structuredContent)
    message = "unavailable" if status else "Call failed: offline"
    assert json.loads(text) == {"error": message}
    dispatch = _dispatch(tmp_path, text, details)
    assert dispatch["response_status"] == (status or 500)
    assert dispatch["response_body"] == text


@pytest.mark.parametrize(
    ("server", "tool", "expected"),
    [
        ("ce-mock-T001", "lookup", 500),
        ("other", "lookup", 200),
        ("ce-mock-T001", "other", 200),
    ],
)
def test_only_matched_mock_errors_count(
    tmp_path: Path, server: str, tool: str, expected: int
) -> None:
    details = {"mcpServer": server, "mcpTool": tool, "status": "error"}
    assert _dispatch(tmp_path, "{}", details)["response_status"] == expected
