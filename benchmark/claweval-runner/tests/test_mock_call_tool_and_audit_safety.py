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

"""Offline safety tests for MockServiceManager.get_audit_data and _call_tool."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
import yaml
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult

from ce_runner import mcp_mock_services
from ce_runner.mcp_mock_services import AuditHTTPServer, MockServiceManager


def _write_task(tmp_path: Path, data: dict[str, object]) -> Path:
    path = tmp_path / "tasks" / "T001" / "task.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_get_audit_data_tolerates_malformed_services_and_entries(
    tmp_path: Path,
) -> None:
    task = _write_task(
        tmp_path,
        {
            "task_id": "T1",
            "services": [
                {"port": 9100},
                {"name": 42, "port": 9100},
                {"name": "   ", "port": 9100},
                {"name": "rss", "port": 9100},
            ],
        },
    )
    mgr = MockServiceManager(task)
    mgr.services.insert(0, "not-a-dict")  # type: ignore[arg-type]
    mgr._audit_log = [
        None,  # type: ignore[list-item]
        "bad-entry",  # type: ignore[list-item]
        {"url": 123, "request": {}, "response": {}, "timestamp": 1700000000.0},
        {"url": "http://[::1:broken", "request": {}, "response": {}, "timestamp": 1700000000.0},
        {"url": "http://127.0.0.1:9100/missing-ts", "request": {"a": 1}, "response": {"ok": 1}},
        {"url": "http://127.0.0.1:9100/none-ts", "request": {}, "response": {}, "timestamp": None},
        {"url": "http://127.0.0.1:9100/bool-ts", "request": {}, "response": {}, "timestamp": True},
        {"url": "http://127.0.0.1:9100/str-ts", "request": {}, "response": {}, "timestamp": "bad"},
        {"url": "http://127.0.0.1:9100/nan-ts", "request": {}, "response": {}, "timestamp": float("nan")},
        {"url": "http://127.0.0.1:9100/inf-ts", "request": {}, "response": {}, "timestamp": float("inf")},
        {"url": "http://127.0.0.1:9100/huge-ts", "request": {}, "response": {}, "timestamp": 1e30},
        {
            "url": "http://127.0.0.1:9100/valid-ts?limit=2",
            "request": {"limit": 2},
            "response": {"items": [1, 2]},
            "timestamp": 1700000000.0,
        },
    ]

    data = mgr.get_audit_data()
    assert list(data.keys()) == ["rss"]
    calls = data["rss"]["calls"]
    assert [c["endpoint"] for c in calls] == [
        "/missing-ts",
        "/none-ts",
        "/bool-ts",
        "/str-ts",
        "/nan-ts",
        "/inf-ts",
        "/huge-ts",
        "/valid-ts?limit=2",
    ]
    assert [c["timestamp"] for c in calls[:-1]] == [""] * 7
    assert calls[-1]["timestamp"] == "2023-11-14T22:13:20+00:00"

    server = AuditHTTPServer(mgr, port=0)
    server.start()
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            resp = client.get(f"http://127.0.0.1:{server.port}/audit")
        assert resp.status_code == 200
        assert resp.json() == data
    finally:
        server.stop()


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        "{not-valid-json",
        "",
        "   ",
        "[1, 2, 3]",
        "42",
        '"plain-string"',
        "null",
        "true",
        '{"x": NaN}',
        pytest.param("[" * 1500 + "]" * 1500, id="deeply-nested-json"),
        [1, 2, 3],
        123,
        None,
    ],
)
def test_call_tool_rejects_invalid_or_non_object_kwargs_without_backend_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_kwargs: object
) -> None:
    task = _write_task(
        tmp_path,
        {
            "task_id": "T1",
            "services": [{"name": "svc", "port": 9100}],
            "tools": [
                {
                    "name": "search",
                    "input_schema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                    },
                }
            ],
            "tool_endpoints": [
                {
                    "tool_name": "search",
                    "url": "http://127.0.0.1:9100/search",
                    "method": "POST",
                }
            ],
        },
    )
    mgr = MockServiceManager(task)

    def fail_client(*args: object, **kwargs: object) -> None:
        raise AssertionError("mock backend must not be called for invalid kwargs")

    monkeypatch.setattr(mcp_mock_services.httpx, "AsyncClient", fail_client)

    text, status = asyncio.run(mgr._call_tool("search", kwargs=bad_kwargs))
    assert status == 400
    payload = json.loads(text)
    assert "error" in payload
    assert "kwargs" in payload["error"]
    assert "search" in payload["error"]
    assert mgr.audit_log == []


def test_call_tool_allows_valid_wrapped_kwargs_and_declared_kwargs_property(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _write_task(
        tmp_path,
        {
            "task_id": "T1",
            "services": [{"name": "svc", "port": 9100}],
            "tools": [
                {
                    "name": "search",
                    "input_schema": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                    },
                },
                {
                    "name": "raw_kwargs",
                    "input_schema": {
                        "type": "object",
                        "properties": {"kwargs": {"type": "string"}},
                    },
                },
            ],
            "tool_endpoints": [
                {"tool_name": "search", "url": "http://127.0.0.1:9100/search", "method": "POST"},
                {"tool_name": "raw_kwargs", "url": "http://127.0.0.1:9100/raw", "method": "POST"},
            ],
        },
    )
    mgr = MockServiceManager(task)
    sent: list[tuple[str, object]] = []

    class CaptureClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> CaptureClient:
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

        async def request(
            self, method: str, url: str, params: object = None, json: object = None
        ) -> SimpleNamespace:
            sent.append((url, json))
            return SimpleNamespace(
                status_code=200,
                content=b'{"ok": true}',
                text='{"ok": true}',
                json=lambda: {"ok": True},
            )

    monkeypatch.setattr(mcp_mock_services.httpx, "AsyncClient", CaptureClient)

    _, status1 = asyncio.run(mgr._call_tool("search", kwargs='{"query": "hi"}'))
    _, status2 = asyncio.run(mgr._call_tool("search", kwargs={"query": "dict"}))
    _, status3 = asyncio.run(mgr._call_tool("raw_kwargs", kwargs="{not-valid-json"))

    assert (status1, status2, status3) == (200, 200, 200)
    assert sent == [
        ("http://127.0.0.1:9100/search", {"query": "hi"}),
        ("http://127.0.0.1:9100/search", {"query": "dict"}),
        ("http://127.0.0.1:9100/raw", {"kwargs": "{not-valid-json"}),
    ]


def test_call_tool_uses_first_match_wins_for_duplicate_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _write_task(
        tmp_path,
        {
            "task_id": "T1",
            "services": [{"name": "svc", "port": 9100}],
            "tools": [
                {
                    "name": "lookup",
                    "input_schema": {
                        "type": "object",
                        "properties": {"kwargs": {"type": "string"}},
                    },
                },
                {
                    "name": "lookup",
                    "input_schema": {
                        "type": "object",
                        "properties": {"other": {"type": "string"}},
                    },
                },
            ],
            "tool_endpoints": [
                {"tool_name": "lookup", "url": "http://127.0.0.1:9100/first", "method": "GET"},
                {"tool_name": "lookup", "url": "http://127.0.0.1:9100/second", "method": "POST"},
            ],
        },
    )
    mgr = MockServiceManager(task)
    # Give the duplicate second entry a distinct endpoint so last-match-wins would hit it.
    mgr.tool_endpoints[1]["endpoint_url"] = "http://127.0.0.1:9100/second"
    mgr.tool_endpoints[1]["endpoint_method"] = "POST"

    seen: list[tuple[str, str, object, object]] = []

    class CaptureClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> CaptureClient:
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

        async def request(
            self, method: str, url: str, params: object = None, json: object = None
        ) -> SimpleNamespace:
            seen.append((method, url, params, json))
            return SimpleNamespace(
                status_code=200,
                content=b'{"matched": "first"}',
                text='{"matched": "first"}',
                json=lambda: {"matched": "first"},
            )

    monkeypatch.setattr(mcp_mock_services.httpx, "AsyncClient", CaptureClient)

    text, status = asyncio.run(mgr._call_tool("lookup", kwargs="{raw-kept}"))
    assert status == 200
    assert json.loads(text) == {"matched": "first"}
    assert seen == [
        ("GET", "http://127.0.0.1:9100/first", {"kwargs": "{raw-kept}"}, None)
    ]


def test_call_tool_catches_recursion_error_from_deep_json_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _write_task(
        tmp_path,
        {
            "task_id": "T1",
            "services": [{"name": "svc", "port": 9100}],
            "tools": [{"name": "deep"}],
            "tool_endpoints": [
                {"tool_name": "deep", "url": "http://127.0.0.1:9100/deep", "method": "POST"}
            ],
        },
    )
    mgr = MockServiceManager(task)
    deep_body = "[" * 2000 + "]" * 2000
    deep_response = httpx.Response(201, content=deep_body.encode("utf-8"))

    class DeepClient:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> DeepClient:
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

        async def request(
            self, method: str, url: str, params: object = None, json: object = None
        ) -> httpx.Response:
            return deep_response

    monkeypatch.setattr(mcp_mock_services.httpx, "AsyncClient", DeepClient)

    text, status = asyncio.run(mgr._call_tool("deep", q="nested"))
    assert status == 201
    parsed = json.loads(text)
    assert parsed == {"status_code": 201, "body": deep_body}
    assert len(mgr.audit_log) == 1
    assert mgr.audit_log[0]["response"] == {"status_code": 201, "body": deep_body}
    assert mgr.audit_log[0]["status"] == 201


def test_fastmcp_reports_invalid_kwargs_400_via_call_tool_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _write_task(
        tmp_path,
        {
            "task_id": "T001",
            "tools": [{"name": "lookup"}],
            "tool_endpoints": [
                {"tool_name": "lookup", "url": "http://127.0.0.1:9100/lookup"}
            ],
        },
    )
    argv = [
        "mcp_mock_services.py",
        "--task-yaml",
        str(task),
        "--mcp-only",
        "--no-start-services",
    ]
    with (
        patch.object(mcp_mock_services.sys, "argv", argv),
        patch.object(FastMCP, "run", autospec=True) as run,
    ):
        mcp_mock_services.main()
    server = run.call_args.args[0]
    tool = server._tool_manager.get_tool("lookup")
    assert tool is not None
    closure = dict(
        zip(
            tool.fn.__code__.co_freevars,
            (cell.cell_contents for cell in (tool.fn.__closure__ or ())),
        )
    )
    result = asyncio.run(closure["call_fn"]("lookup", kwargs="{bad"))
    assert isinstance(result, CallToolResult)
    assert result.isError is True
    assert result.structuredContent == {"clawEvalStatus": 400}
    assert "error" in json.loads(result.content[0].text)
