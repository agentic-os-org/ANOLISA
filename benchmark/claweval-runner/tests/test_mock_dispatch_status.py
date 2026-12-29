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

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from ce_runner import mcp_mock_services
from ce_runner.mcp_names import mock_mcp_name, sandbox_mcp_name
from ce_runner.session_trace_converter import convert_session_to_trace
from tests.test_mcp_server_key_truncation import sanitize_server_name


def _dispatch(
    tmp_path: Path,
    text: str,
    details: dict | None,
    *,
    server: str = "ce-mock-T001",
    task_id: str = "T001",
    named: bool = True,
) -> dict:
    name = f"{server}__lookup"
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
    if not named:
        del messages[1]["toolName"]
    if details is None:
        del messages[1]["details"]
    session = tmp_path / "session.jsonl"
    session.write_text(
        "".join(json.dumps({"type": "message", "message": m}) + "\n" for m in messages),
        encoding="utf-8",
    )
    trace = tmp_path / "trace.jsonl"
    task = {"task_id": task_id, "tools": [{"name": "lookup"}]}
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


@pytest.mark.parametrize("server", ["ce-mock-T002", "ce-sb-T002", "ce-mock-ff8b31a1df3dfa58e5831a"])
@pytest.mark.parametrize("status", ["ok", "error"])
def test_foreign_native_result_preserves_trace(tmp_path: Path, server: str, status: str) -> None:
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(b"previous trace")
    details = {"mcpServer": server, "mcpTool": "lookup", "status": status}
    with pytest.raises(ValueError, match="MCP server does not match"):
        _dispatch(tmp_path, "{}", details, server=server)
    assert trace.read_bytes() == b"previous trace"


@pytest.mark.parametrize(
    "server", ["ce-mock-T002", "ce-sb-T002", "ce-mock-ff8b31a1df3dfa58e5831a"]
)
@pytest.mark.parametrize("details", [None, {}, {"mcpTool": "lookup"}])
def test_named_reply_identifies_foreign_server_without_metadata(
    tmp_path: Path, server: str, details: dict | None
) -> None:
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(b"previous trace")
    with pytest.raises(ValueError, match="MCP server does not match"):
        _dispatch(tmp_path, "{}", details, server=server)
    assert trace.read_bytes() == b"previous trace"


@pytest.mark.parametrize(
    "identity",
    [{}, {"mcpTool": "lookup"}, {"mcpServer": "ce-mock-T001"}],
)
@pytest.mark.parametrize("status", [404, 503])
def test_named_mock_preserves_partial_error_receipt(
    tmp_path: Path, identity: dict, status: int
) -> None:
    details = {
        **identity,
        "status": "error",
        "structuredContent": {"clawEvalStatus": status},
    }
    text = '{"detail":"Not Found"}'
    dispatch = _dispatch(tmp_path, text, details)
    assert dispatch["response_status"] == status
    assert dispatch["response_body"] == text
    events = map(json.loads, (tmp_path / "trace.jsonl").read_bytes().splitlines())
    result = next(
        block
        for event in events
        for block in event.get("message", {}).get("content", [])
        if block["type"] == "tool_result"
    )
    assert result["is_error"] is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"mcpTool": "other"},
        {"mcpServer": "ce-mock-T002"},
        {"status": "ok"},
        {"structuredContent": {}},
        {"structuredContent": {"clawEvalStatus": 200}},
        {"structuredContent": {"clawEvalStatus": "404"}},
    ],
)
def test_named_mock_requires_consistent_error_receipt(
    tmp_path: Path, overrides: dict
) -> None:
    details = {
        "status": "error",
        "structuredContent": {"clawEvalStatus": 404},
        **overrides,
    }
    assert _dispatch(tmp_path, "{}", details)["response_status"] == 200


@pytest.mark.parametrize("kwargs", [{"named": False}, {"server": "ce-sb-T001"}])
def test_partial_receipt_needs_a_named_mock(tmp_path: Path, kwargs: dict) -> None:
    details = {"status": "error", "structuredContent": {"clawEvalStatus": 404}}
    assert _dispatch(tmp_path, "{}", details, **kwargs)["response_status"] == 200


def test_unnamed_legacy_reply_still_matches_by_id(tmp_path: Path) -> None:
    event = _dispatch(tmp_path, "{}", None, server="ce-mock-test", named=False)
    assert event["tool_name"] == "lookup"
    assert event["response_status"] == 200


@pytest.mark.parametrize("metadata", [True, False])
@pytest.mark.parametrize(
    ("server", "task_id"),
    [
        ("ce-mock-ff8b31a1df3dfa58e5831a", "T093_pinbench_email_triage_report"),
        ("ce-mock-T001__v2", "T001__v2"),
        ("ce-sb-T001", "T001"),
        ("ce-mock-T001", " T001 "),
        (
            "ce-mock-T093_pinbench_email_triage_report",
            "T093_pinbench_email_triage_report",
        ),
        ("external", "T001"),
    ],
)
def test_matching_or_external_server(
    tmp_path: Path, server: str, task_id: str, metadata: bool
) -> None:
    details = {"mcpServer": server, "mcpTool": "lookup"} if metadata else None
    event = _dispatch(tmp_path, "{}", details, server=server, task_id=task_id)
    assert event["tool_name"] == "lookup"
    assert event["response_status"] == 200


@pytest.mark.parametrize(
    ("task_id", "server"),
    [
        ("T093__v2", "ce-mock-T093__v2"),
        ("T093_", "ce-mock-T093_"),
        ("T093__v2", "ce-sb-T093__v2"),
        (
            "T093__pinbench_email_triage_report",
            "ce-mock-T093__pinbench_email_triage_report",
        ),
    ],
)
def test_server_separator_inside_task_id(
    tmp_path: Path, task_id: str, server: str
) -> None:
    details = {"mcpServer": server, "mcpTool": "lookup"}
    event = _dispatch(tmp_path, "{}", details, server=server, task_id=task_id)
    assert event["tool_name"] == "lookup"
    assert event["response_status"] == 200


def test_literal_unknown_is_an_explicit_task_id(tmp_path: Path) -> None:
    details = {"mcpServer": "ce-mock-T001", "mcpTool": "lookup"}
    with pytest.raises(ValueError, match="MCP server does not match"):
        _dispatch(tmp_path, "{}", details, task_id="unknown")


@pytest.mark.parametrize(
    "task_id",
    ["M084_v2.1-alpha", "T001 demo", "T001@home", "任务001"],
)
@pytest.mark.parametrize(
    ("func", "prefix"),
    [(mock_mcp_name, "ce-mock-"), (sandbox_mcp_name, "ce-sb-")],
)
def test_native_dispatch_accepts_gateway_sanitized_task_server(
    tmp_path: Path, func, prefix: str, task_id: str
) -> None:
    server = sanitize_server_name(func(task_id))
    details = {"mcpServer": server, "mcpTool": "lookup"}
    event = _dispatch(tmp_path, "{}", details, server=server, task_id=task_id)
    assert event["response_status"] == 200


@pytest.mark.parametrize(
    ("func", "prefix"),
    [(mock_mcp_name, "ce-mock-"), (sandbox_mcp_name, "ce-sb-")],
)
def test_native_dispatch_accepts_legacy_full_unsafe_name(
    tmp_path: Path, func, prefix: str
) -> None:
    task_id = "M084_v2.1-alpha"
    legacy = f"{prefix}{task_id}"
    details = {"mcpServer": legacy, "mcpTool": "lookup"}
    event = _dispatch(tmp_path, "{}", details, server=legacy, task_id=task_id)
    assert event["response_status"] == 200


@pytest.mark.parametrize(
    ("func", "prefix"),
    [(mock_mcp_name, "ce-mock-"), (sandbox_mcp_name, "ce-sb-")],
)
def test_native_dispatch_rejects_other_unsafe_task_server(
    tmp_path: Path, func, prefix: str
) -> None:
    task_id = "M084_v2.1-alpha"
    other = func("M084_v2.2-beta")
    details = {"mcpServer": other, "mcpTool": "lookup"}
    with pytest.raises(ValueError, match="MCP server does not match"):
        _dispatch(tmp_path, "{}", details, server=other, task_id=task_id)


def test_native_dispatch_rejects_collision_pair_gateway_name(tmp_path: Path) -> None:
    task_id = "T001.a"
    colliding = sanitize_server_name(f"ce-mock-{task_id}")
    assert colliding == mock_mcp_name("T001-a")
    details = {"mcpServer": colliding, "mcpTool": "lookup"}
    with pytest.raises(ValueError, match="MCP server does not match"):
        _dispatch(tmp_path, "{}", details, server=colliding, task_id=task_id)
