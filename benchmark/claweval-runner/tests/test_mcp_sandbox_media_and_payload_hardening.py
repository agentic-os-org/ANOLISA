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

"""Offline tests for mcp_sandbox_tools payload, HTTP status, media, and async offloading."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import types
from pathlib import Path

import httpx
import pytest
from mcp.types import ImageContent, TextContent

from ce_runner import mcp_sandbox_tools as mst


# ---------------------------------------------------------------------------
# _translate_payload() Bash timeout ms -> seconds hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("non_positive", [0, -1, -5000, -0.0, -0.5])
def test_translate_payload_omits_non_positive_bash_timeout(
    non_positive: int | float,
) -> None:
    payload = mst._translate_payload(
        "Bash", {"command": "echo hi", "timeout": non_positive}
    )
    assert payload == {"command": "echo hi"}
    assert "timeout_seconds" not in payload


@pytest.mark.parametrize(
    ("raw_ms", "expected_s"),
    [
        (1, 1),
        (500, 1),
        (999, 1),
        (1000, 1),
        (1001, 2),
        (1500, 2),
        (1500.1, 2),
        (2500.0, 3),
        (0.001, 1),
        (1e-320, 1),
        (120000, 120),
        (300000, 300),
    ],
)
def test_translate_payload_ceils_positive_bash_timeout(
    raw_ms: int | float, expected_s: int
) -> None:
    payload = mst._translate_payload(
        "Bash", {"command": "echo hi", "timeout": raw_ms}
    )
    assert payload == {"command": "echo hi", "timeout_seconds": expected_s}


def test_translate_payload_caps_huge_finite_and_omits_non_finite_bash_timeout() -> None:
    for huge in (10**20, 1e308):
        payload = mst._translate_payload(
            "Bash", {"command": "echo hi", "timeout": huge}
        )
        assert payload["timeout_seconds"] == mst._MAX_TOOL_TIMEOUT_S

    for invalid in (10**400, float("nan"), float("inf"), float("-inf"), True, False, "1000"):
        payload = mst._translate_payload(
            "Bash", {"command": "echo hi", "timeout": invalid}
        )
        assert payload == {"command": "echo hi"}


# ---------------------------------------------------------------------------
# _call_container() strict RFC 8259 payload validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_params",
    [
        {"url": "http://example.com", "wait_seconds": float("nan"), "frame_count": 4},
        {"url": "http://example.com", "wait_seconds": float("inf"), "frame_count": 4},
        {"url": "http://example.com", "wait_seconds": float("-inf"), "frame_count": 4},
        {"path": "/workspace/a.png", "nested": {"x": [float("nan")]}},
        {"path": Path("/workspace/a.png")},
        {"path": "/workspace/a.png", "obj": object()},
    ],
)
def test_call_container_rejects_non_strict_json_payload_before_http_call(
    monkeypatch: pytest.MonkeyPatch,
    bad_params: dict,
) -> None:
    client_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def _record_client(*args: object, **kwargs: object) -> object:
        client_calls.append((args, kwargs))
        raise RuntimeError("unexpected client construction")

    monkeypatch.setattr(mst.httpx, "Client", _record_client)
    raw = mst._call_container("http://localhost:32778", "BrowserScreenshot", bad_params)
    parsed = json.loads(raw)
    assert client_calls == [], "httpx.Client must not be called for invalid JSON payload"
    assert "error" in parsed
    assert "Invalid container payload" in parsed["error"]


def test_call_container_rejects_circular_payload_and_non_mapping_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def _record_client(*args: object, **kwargs: object) -> object:
        client_calls.append((args, kwargs))
        raise RuntimeError("unexpected client construction")

    monkeypatch.setattr(mst.httpx, "Client", _record_client)
    cyclic: dict = {"file_path": "/workspace/x"}
    cyclic["self"] = cyclic
    res_cycle = json.loads(mst._call_container("http://localhost:32778", "Read", cyclic))
    assert client_calls == []
    assert "error" in res_cycle
    assert "Invalid container payload" in res_cycle["error"]

    res_non_dict = json.loads(
        mst._call_container("http://localhost:32778", "Read", ["not-a-mapping"])  # type: ignore[arg-type]
    )
    assert client_calls == []
    assert "error" in res_non_dict
    assert "Invalid container payload" in res_non_dict["error"]


def test_call_container_preserves_client_post_json_keyword_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict]] = []

    class FakeResponse:
        status_code = 200
        content = b'{"ok": true}'

    class FakeClient:
        def __init__(self, timeout: float, **kwargs: object) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def post(self, endpoint: str, *, json: dict) -> FakeResponse:
            calls.append((endpoint, json))
            return FakeResponse()

    monkeypatch.setattr(mst.httpx, "Client", FakeClient)
    reply = json.loads(
        mst._call_container("http://localhost:32778/", "Read", {"file_path": "/a.txt"})
    )
    assert reply == {"ok": True}
    assert calls == [("http://localhost:32778/read", {"path": "/a.txt"})]


# ---------------------------------------------------------------------------
# _call_container() non-2xx HTTP status handling (including 3xx redirects)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [100, 301, 302, 307, 308, 400, 503])
def test_call_container_treats_any_non_2xx_json_response_as_error(
    monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    body_payload = {"redirect": "/login"}
    real_client = httpx.Client
    transport = httpx.MockTransport(
        lambda req: httpx.Response(status_code, json=body_payload)
    )
    monkeypatch.setattr(
        mst.httpx,
        "Client",
        lambda **kw: real_client(transport=transport, **kw),
    )

    result = json.loads(
        mst._call_container("http://localhost:32778", "Read", {"file_path": "/a"})
    )
    assert f"HTTP {status_code}" in result["error"]
    assert result["status_code"] == status_code
    assert result["detail"] == body_payload


def test_call_container_preserves_explicit_error_field_and_wraps_non_error_3xx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        httpx.Response(302, json={"error": "redirect blocked"}),
        httpx.Response(302, json={"ok": True}),
    ]
    idx = 0

    def handle(_req: httpx.Request) -> httpx.Response:
        nonlocal idx
        resp = responses[idx]
        idx += 1
        return resp

    real_client = httpx.Client
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        mst.httpx,
        "Client",
        lambda **kw: real_client(transport=transport, **kw),
    )
    explicit = json.loads(
        mst._call_container("http://localhost:32778", "Read", {"file_path": "/a"})
    )
    assert explicit == {"error": "redirect blocked"}

    wrapped = json.loads(
        mst._call_container("http://localhost:32778", "Read", {"file_path": "/a"})
    )
    assert wrapped["status_code"] == 302
    assert "HTTP 302" in wrapped["error"]
    assert wrapped["detail"] == {"ok": True}


# ---------------------------------------------------------------------------
# _call_container() bounded non-JSON error body decoding
# ---------------------------------------------------------------------------


def test_call_container_bounds_non_json_error_decoding_without_accessing_resp_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    huge_html = b"<html>" + (b"E" * (4 * 1024 * 1024)) + b"</html>"

    class NoTextResponse:
        status_code = 502
        content = huge_html
        encoding = "utf-8"

        @property
        def text(self) -> str:
            raise AssertionError("Must slice resp.content before decoding instead of accessing resp.text")

    class FakeClient:
        def __init__(self, timeout: float, **kwargs: object) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def post(self, endpoint: str, json: dict) -> NoTextResponse:
            return NoTextResponse()

    monkeypatch.setattr(mst.httpx, "Client", FakeClient)

    result = json.loads(
        mst._call_container("http://localhost:32778", "Read", {"file_path": "/a"})
    )
    prefix = "Container returned non-JSON response (HTTP 502): "
    assert result["error"].startswith(prefix)
    snippet = result["error"][len(prefix):]
    assert len(snippet) == mst._MAX_ERROR_BODY_CHARS
    assert snippet.startswith("<html>EEE")


def test_call_container_handles_invalid_utf8_large_error_body_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_bytes = b"\xff\xfeBad Gateway " + (b"Z" * (1024 * 1024))

    class NoTextBinaryResponse:
        status_code = 500
        content = raw_bytes
        encoding = "utf-8"

        @property
        def text(self) -> str:
            raise AssertionError("Must not access resp.text")

    class FakeClient:
        def __init__(self, timeout: float, **kwargs: object) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def post(self, endpoint: str, json: dict) -> NoTextBinaryResponse:
            return NoTextBinaryResponse()

    monkeypatch.setattr(mst.httpx, "Client", FakeClient)

    result = json.loads(
        mst._call_container("http://localhost:32778", "Read", {"file_path": "/a"})
    )
    assert "HTTP 500" in result["error"]
    assert "Bad Gateway" in result["error"]
    assert len(result["error"]) <= mst._MAX_ERROR_BODY_CHARS + 64


# ---------------------------------------------------------------------------
# _coverage_warning() & _build_media_result() hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_max_frames", [0, -1, -100])
def test_coverage_warning_ignores_non_positive_max_frames(
    bad_max_frames: int,
) -> None:
    raw = json.dumps(
        {
            "media_type": "video",
            "frames": [{"timestamp_s": 0.0}, {"timestamp_s": 1.0}],
        }
    )
    assert mst._coverage_warning(raw, 60.0, bad_max_frames, 1.0) is None


def test_coverage_warning_handles_huge_int_timestamps_without_overflow() -> None:
    raw_mixed = json.dumps(
        {
            "media_type": "video",
            "frames": [
                {"timestamp_s": 10**400},
                {"timestamp_s": 1.0},
                {"timestamp_s": 2.0},
            ],
        }
    )
    warning = mst._coverage_warning(raw_mixed, 60.0, 3, 1.0)
    assert warning is not None
    assert "coverage 1.0-2.0s" in warning

    raw_only_huge = json.dumps(
        {
            "media_type": "video",
            "frames": [{"timestamp_s": 10**400}, {"timestamp_s": -(10**400)}],
        }
    )
    assert mst._coverage_warning(raw_only_huge, 60.0, 2, 1.0) is None


@pytest.mark.parametrize("subnormal_fps", [1e-320, 1e-315, 5e-324])
def test_coverage_warning_guards_subnormal_fps_reciprocal_overflow(
    subnormal_fps: float,
) -> None:
    raw = json.dumps(
        {
            "media_type": "video",
            "frames": [{"timestamp_s": 0.0}, {"timestamp_s": 2.0}],
        }
    )
    warning = mst._coverage_warning(raw, 60.0, 2, subnormal_fps)
    assert warning is not None
    assert "WARNING: max_frames (2) limit reached" in warning
    assert "60.0s" in warning


def test_build_media_result_sets_frame_count_to_retained_valid_frames() -> None:
    raw = json.dumps(
        {
            "media_type": "video",
            "frames": [
                "not-a-dict",
                None,
                42,
                ["nested-list"],
                {"index": 0, "timestamp_s": 1.5, "image_b64": "YQ==", "mime_type": "image/png"},
                {"index": 1, "timestamp_s": 3.0, "image_b64": "Yg==", "mime_type": "image/jpeg"},
            ],
        }
    )
    result = mst._build_media_result(raw)
    assert result is not None
    assert len(result) == 3
    assert isinstance(result[0], ImageContent)
    assert isinstance(result[1], ImageContent)
    assert isinstance(result[2], TextContent)

    summary = json.loads(result[2].text)
    assert summary["frame_count"] == 2
    assert len(summary["frames"]) == 2
    assert [f["timestamp_s"] for f in summary["frames"]] == [1.5, 3.0]


# ---------------------------------------------------------------------------
# Async event-loop offloading via asyncio.to_thread across all 9 FastMCP tools
# ---------------------------------------------------------------------------


def _capture_registered_mcp_tools(
    monkeypatch: pytest.MonkeyPatch,
    sandbox_url: str = "http://localhost:32778/",
) -> dict[str, object]:
    """Run main() with a stub FastMCP to capture all 9 async tool handlers."""
    registered: dict[str, object] = {}
    server_meta: dict[str, object] = {}

    class StubFastMCP:
        def __init__(self, *, name: str, instructions: str) -> None:
            server_meta["name"] = name
            server_meta["instructions"] = instructions

        def tool(self, *, name: str, description: str = ""):
            def decorator(fn):
                registered[name] = fn
                return fn

            return decorator

        def run(self) -> None:
            server_meta["ran"] = True

    fake_fastmcp_mod = types.ModuleType("mcp.server.fastmcp")
    setattr(fake_fastmcp_mod, "FastMCP", StubFastMCP)
    fake_server_pkg = types.ModuleType("mcp.server")
    setattr(fake_server_pkg, "fastmcp", fake_fastmcp_mod)

    monkeypatch.setitem(sys.modules, "mcp.server", fake_server_pkg)
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fake_fastmcp_mod)
    monkeypatch.setattr(
        mst.sys,
        "argv",
        ["mcp_sandbox_tools.py", "--sandbox-url", sandbox_url],
    )
    mst.main()
    assert server_meta.get("ran") is True
    assert server_meta.get("name") == "claw-eval-sandbox-sandbox"
    return registered


def test_all_nine_fastmcp_handlers_offload_call_container_via_to_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = _capture_registered_mcp_tools(monkeypatch)
    assert set(tools.keys()) == set(mst._PATH_MAP.keys())

    to_thread_calls: list[tuple[object, tuple[object, ...]]] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append((func, args))
        return await real_to_thread(func, *args, **kwargs)

    def fake_call_container(sandbox_url: str, tool_name: str, params: dict) -> str:
        assert sandbox_url == "http://localhost:32778"
        if tool_name == "BrowserScreenshot":
            return json.dumps(
                {
                    "title": "Demo",
                    "frames": [{"image_b64": "YQ==", "mime_type": "image/png"}],
                }
            )
        if tool_name == "ReadMedia":
            return json.dumps(
                {
                    "media_type": "video",
                    "frames": [
                        {"timestamp_s": 0.0, "image_b64": "YQ==", "mime_type": "image/png"},
                        {"timestamp_s": 1.0, "image_b64": "Yg==", "mime_type": "image/png"},
                    ],
                }
            )
        return json.dumps({"tool": tool_name, "params": params})

    monkeypatch.setattr(mst.asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(mst, "_call_container", fake_call_container)

    async def _invoke_all() -> None:
        r_bash = json.loads(await tools["Bash"](command="echo ok"))  # type: ignore[misc]
        assert r_bash["tool"] == "Bash"

        r_read = json.loads(await tools["Read"](file_path="/workspace/a.txt"))  # type: ignore[misc]
        assert r_read["tool"] == "Read"

        r_write = json.loads(await tools["Write"](file_path="/workspace/b.txt", content="hi"))  # type: ignore[misc]
        assert r_write["tool"] == "Write"

        r_edit = json.loads(
            await tools["Edit"](file_path="/workspace/b.txt", old_string="hi", new_string="yo")  # type: ignore[misc]
        )
        assert r_edit["tool"] == "Edit"

        r_glob = json.loads(await tools["Glob"](pattern="*.py"))  # type: ignore[misc]
        assert r_glob["tool"] == "Glob"

        r_grep = json.loads(await tools["Grep"](pattern="foo"))  # type: ignore[misc]
        assert r_grep["tool"] == "Grep"

        r_shot = await tools["BrowserScreenshot"](url="http://localhost:8000")  # type: ignore[misc]
        assert len(r_shot) == 2
        assert isinstance(r_shot[0], TextContent)
        assert isinstance(r_shot[1], ImageContent)

        r_media = await tools["ReadMedia"](  # type: ignore[misc]
            path="/workspace/v.mp4",
            max_frames=2,
            fps=0.1,
            end_time=20.0,
        )
        assert len(r_media) == 3
        assert isinstance(r_media[-1], TextContent)
        assert "WARNING: max_frames (2) limit reached" in r_media[-1].text

        r_dl = json.loads(await tools["Download"](path="/workspace/out.bin"))  # type: ignore[misc]
        assert r_dl["tool"] == "Download"

    asyncio.run(_invoke_all())

    assert len(to_thread_calls) == 9
    assert [args[1] for func, args in to_thread_calls] == [
        "Bash",
        "Read",
        "Write",
        "Edit",
        "Glob",
        "Grep",
        "BrowserScreenshot",
        "ReadMedia",
        "Download",
    ]
    assert all(func is fake_call_container for func, _ in to_thread_calls)


def test_fastmcp_handler_does_not_block_asyncio_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = _capture_registered_mcp_tools(monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    worker_threads: list[int] = []

    def blocking_call_container(sandbox_url: str, tool_name: str, params: dict) -> str:
        worker_threads.append(threading.get_ident())
        entered.set()
        assert release.wait(timeout=1.5), "Event loop stalled instead of releasing worker"
        return json.dumps({"ok": True})

    monkeypatch.setattr(mst, "_call_container", blocking_call_container)

    async def _run_concurrent() -> tuple[dict, int, int]:
        loop_thread = threading.get_ident()
        task = asyncio.create_task(tools["Bash"](command="sleep 10"))  # type: ignore[misc]

        ticks = 0
        while not entered.is_set():
            ticks += 1
            await asyncio.sleep(0.005)
            assert ticks < 500, "Worker thread never entered _call_container"

        # Prove the event loop continues ticking while _call_container is blocked.
        for _ in range(5):
            ticks += 1
            await asyncio.sleep(0.005)

        release.set()
        raw = await task
        return json.loads(raw), loop_thread, ticks

    result, loop_thread, ticks = asyncio.run(_run_concurrent())
    assert result == {"ok": True}
    assert ticks >= 5
    assert len(worker_threads) == 1
    assert worker_threads[0] != loop_thread
