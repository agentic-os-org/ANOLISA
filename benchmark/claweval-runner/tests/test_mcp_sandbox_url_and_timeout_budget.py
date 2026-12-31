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

"""Offline tests for mcp_sandbox_tools URL, loopback, task_id, and timeout budget hardening."""

from __future__ import annotations

import builtins
import json
import math
from pathlib import Path

import httpx
import pytest

from ce_runner import mcp_sandbox_tools as mst


# ---------------------------------------------------------------------------
# _validate_sandbox_url()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("http://localhost", "http://localhost"),
        ("http://localhost/", "http://localhost"),
        ("http://localhost:32778", "http://localhost:32778"),
        ("http://localhost:32778/", "http://localhost:32778"),
        ("http://localhost:32778///", "http://localhost:32778"),
        ("https://sandbox.internal:8443/api/", "https://sandbox.internal:8443/api"),
        ("http://[::1]:32778/", "http://[::1]:32778"),
        ("http://[::1]", "http://[::1]"),
        ("http://localhost.:32778/", "http://localhost.:32778"),
        ("http://app.localhost:32778", "http://app.localhost:32778"),
        ("HTTP://LOCALHOST:32778/", "HTTP://LOCALHOST:32778"),
        ("http://127.0.0.1:1", "http://127.0.0.1:1"),
        ("http://127.0.0.1:65535", "http://127.0.0.1:65535"),
    ],
)
def test_validate_sandbox_url_accepts_and_normalizes_valid_urls(
    raw_url: str, expected: str
) -> None:
    assert mst._validate_sandbox_url(raw_url) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        None,
        12345,
        ["http://localhost:32778"],
        "",
        "   ",
        " http://localhost:32778",
        "http://localhost:32778 ",
        "http://local host:32778",
        "http://localhost:32778\t",
        "http://localhost:32778\n",
        "http://localhost:32778\r",
        "http://localhost:32778\x00",
        "http://localhost:32778\x1b[31m",
        "http://localhost:32778\x85",
        "ftp://localhost:32778",
        "file:///etc/passwd",
        "localhost:32778",
        "/exec",
        "http://",
        "http:///exec",
        "http://:32778",
        "http://localhost:",
        "http://[::1]:",
        "http://[not-ipv6]:32778",
        "http://localhost\\@evil.test:32778",
        "http://localhost:0",
        "http://localhost:65536",
        "http://localhost:99999",
        "http://localhost:-1",
        "http://localhost:abc",
        "http://user:super-secret@localhost:32778",
        "http://api-token-xyz@localhost:32778",
        "http://@localhost:32778",
        "http://localhost:32778?debug=1",
        "http://localhost:32778?",
        "http://localhost:32778#section",
        "http://localhost:32778#",
    ],
)
def test_validate_sandbox_url_rejects_malformed_urls(bad_url: object) -> None:
    with pytest.raises(ValueError) as exc_info:
        mst._validate_sandbox_url(bad_url)
    msg = str(exc_info.value)
    assert "super-secret" not in msg
    assert "api-token-xyz" not in msg


# ---------------------------------------------------------------------------
# main() & _call_container() URL validation wiring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        " http://localhost:32778",
        "http://localhost:32778\nFAKE",
        "http://localhost:99999",
        "http://localhost:0",
        "ftp://localhost:32778",
        "http://user:top-secret-pw@localhost:32778",
        "http://localhost:32778?debug=1",
        "http://localhost:32778#frag",
    ],
)
def test_main_rejects_invalid_sandbox_url_before_logging_or_fastmcp(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_url: str,
) -> None:
    real_import = builtins.__import__

    def _forbid_fastmcp(name: str, *args: object, **kwargs: object) -> object:
        if name == "mcp.server.fastmcp":
            raise AssertionError("FastMCP must not be imported on invalid --sandbox-url")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _forbid_fastmcp)
    monkeypatch.setattr(
        mst.sys,
        "argv",
        ["mcp_sandbox_tools.py", "--sandbox-url", bad_url],
    )
    with pytest.raises(SystemExit) as exc:
        mst.main()

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert err
    assert "[mcp-sandbox] Starting" not in err
    assert "[mcp-sandbox] Container URL" not in err
    assert "top-secret-pw" not in err


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        " http://localhost:32778",
        "http://localhost:32778?debug=1",
        "http://localhost:32778#frag",
        "http://localhost:99999",
        "http://user:leak-secret@localhost:32778",
        "ftp://localhost:32778",
        None,
    ],
)
def test_call_container_returns_json_error_on_invalid_url_without_http_client(
    monkeypatch: pytest.MonkeyPatch,
    bad_url: object,
) -> None:
    client_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def _record_client(*args: object, **kwargs: object) -> object:
        client_calls.append((args, kwargs))
        raise RuntimeError("unexpected client construction")

    monkeypatch.setattr(mst.httpx, "Client", _record_client)
    raw = mst._call_container(bad_url, "Read", {"file_path": "/workspace/a.txt"})  # type: ignore[arg-type]
    parsed = json.loads(raw)
    assert client_calls == [], "httpx.Client must not be constructed for invalid sandbox_url"
    assert "error" in parsed
    assert "Invalid sandbox URL" in parsed["error"]
    assert "leak-secret" not in raw


# ---------------------------------------------------------------------------
# _is_loopback_url() RFC 6761 & trailing-dot recognition
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:32778", True),
        ("http://LOCALHOST:32778", True),
        ("http://localhost.:32778", True),
        ("http://LOCALHOST.:32778", True),
        ("http://sandbox.localhost:32778", True),
        ("http://a.b.LOCALHOST:32778", True),
        ("http://a.b.localhost.:32778", True),
        ("http://127.0.0.1:32778", True),
        ("http://127.42.0.9:32778", True),
        ("http://[::1]:32778", True),
        ("http://[::ffff:127.0.0.1]:32778", True),
        ("http://sandbox.internal:8080", False),
        ("http://notlocalhost:32778", False),
        ("http://localhost.example.com:32778", False),
        ("http://.localhost:32778", False),
        ("http://a..localhost:32778", False),
        ("http://localhost..:32778", False),
        ("http://10.0.0.1:32778", False),
    ],
)
def test_is_loopback_url_recognizes_rfc6761_and_trailing_dot(
    url: str, expected: bool
) -> None:
    assert mst._is_loopback_url(url) is expected


@pytest.mark.parametrize(
    "loopback_url",
    [
        "http://localhost.:32778",
        "http://worker1.localhost:32778",
        "http://WORKER1.LOCALHOST.:32778",
    ],
)
def test_call_container_disables_trust_env_for_rfc6761_loopback_urls(
    monkeypatch: pytest.MonkeyPatch,
    loopback_url: str,
) -> None:
    seen_trust_env: list[bool] = []
    real_client = httpx.Client
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))

    monkeypatch.setattr(
        mst.httpx,
        "Client",
        lambda **kw: (seen_trust_env.append(kw["trust_env"]), real_client(transport=transport, **kw))[1],
    )
    reply = json.loads(mst._call_container(loopback_url, "Read", {"file_path": "/a"}))
    assert reply == {"ok": True}
    assert seen_trust_env == [False]


# ---------------------------------------------------------------------------
# _resolve_sandbox_task_id() control char / newline hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_task_id",
    [
        "T001\n[mcp-sandbox] forged",
        "T001\rFAKE",
        "T001\x00null",
        "T001\x1b[31mred",
        "T001\x85nel",
        "T001\ttab",
        "T001\u2028linesep",
        "T001\u2029parasep",
        "T001 with space",
    ],
)
def test_resolve_sandbox_task_id_rejects_control_chars_and_embedded_whitespace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_task_id: str,
) -> None:
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text(
        f"task_id: {json.dumps(bad_task_id)}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="task_id"):
        mst._resolve_sandbox_task_id(task_yaml)

    real_import = builtins.__import__
    monkeypatch.setattr(
        builtins,
        "__import__",
        lambda name, *a, **k: (
            (_ for _ in ()).throw(AssertionError("FastMCP must not start"))
            if name == "mcp.server.fastmcp"
            else real_import(name, *a, **k)
        ),
    )
    monkeypatch.setattr(
        mst.sys,
        "argv",
        [
            "mcp_sandbox_tools.py",
            "--sandbox-url",
            "http://127.0.0.1:32778",
            "--task-yaml",
            str(task_yaml),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        mst.main()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "[mcp-sandbox] Starting" not in err


def test_resolve_sandbox_task_id_keeps_valid_and_fallback_values(tmp_path: Path) -> None:
    padded = tmp_path / "padded.yaml"
    padded.write_text("task_id: '  T042_demo  '\n", encoding="utf-8")
    assert mst._resolve_sandbox_task_id(padded) == "T042_demo"

    blank = tmp_path / "blank.yaml"
    blank.write_text("task_id: '   '\n", encoding="utf-8")
    assert mst._resolve_sandbox_task_id(blank) == "sandbox"

    omitted = tmp_path / "omitted.yaml"
    omitted.write_text("other: 1\n", encoding="utf-8")
    assert mst._resolve_sandbox_task_id(omitted) == "sandbox"


# ---------------------------------------------------------------------------
# _request_timeout_seconds() overflow & upper-bound capping
# ---------------------------------------------------------------------------


def test_request_timeout_seconds_guards_overflow_and_caps_huge_values() -> None:
    # Product overflows float to inf: must stay finite and capped.
    screenshot_overflow = mst._request_timeout_seconds(
        "BrowserScreenshot", {"wait_seconds": 1e308, "frame_count": 10}
    )
    assert math.isfinite(screenshot_overflow)
    assert screenshot_overflow == mst._MAX_HTTP_TIMEOUT_S

    # Huge finite BrowserScreenshot product must also be capped.
    screenshot_huge = mst._request_timeout_seconds(
        "BrowserScreenshot", {"wait_seconds": 1e308, "frame_count": 1}
    )
    assert math.isfinite(screenshot_huge)
    assert screenshot_huge == mst._MAX_HTTP_TIMEOUT_S

    # Huge finite Bash timeout_seconds must be capped without inf / OverflowError.
    bash_huge_float = mst._request_timeout_seconds("Bash", {"timeout_seconds": 1e308})
    assert math.isfinite(bash_huge_float)
    assert bash_huge_float == mst._MAX_HTTP_TIMEOUT_S

    bash_huge_int = mst._request_timeout_seconds("Bash", {"timeout_seconds": 10**20})
    assert math.isfinite(bash_huge_int)
    assert bash_huge_int == mst._MAX_HTTP_TIMEOUT_S

    # Non-floatable oversized int falls back cleanly to default 120.0.
    assert mst._request_timeout_seconds("Bash", {"timeout_seconds": 10**400}) == 120.0
    assert (
        mst._request_timeout_seconds(
            "BrowserScreenshot", {"wait_seconds": 10**400, "frame_count": 4}
        )
        == 120.0
    )

    # Normal values remain exact.
    assert mst._request_timeout_seconds("Bash", {"timeout_seconds": 120}) == 150.0
    assert mst._request_timeout_seconds("Bash", {"timeout_seconds": 300}) == 330.0
    assert mst._request_timeout_seconds("Bash", {"timeout_seconds": 5}) == 120.0
    assert (
        mst._request_timeout_seconds(
            "BrowserScreenshot", {"wait_seconds": 40.0, "frame_count": 4}
        )
        == 190.0
    )


# ---------------------------------------------------------------------------
# _call_container() monotonic wall-clock deadline across retries + backoff
# ---------------------------------------------------------------------------


def test_call_container_enforces_monotonic_wall_clock_budget_across_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    observed_timeouts: list[float] = []
    observed_sleeps: list[float] = []

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        observed_sleeps.append(seconds)
        now[0] += seconds

    class SlowFailClient:
        def __init__(self, timeout: float, **kwargs: object) -> None:
            self._timeout = timeout
            observed_timeouts.append(timeout)

        def __enter__(self) -> SlowFailClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def post(self, endpoint: str, json: dict) -> object:
            if len(observed_timeouts) == 1:
                # Attempt 0 consumes 118.0s of the 120.0s budget before failing.
                now[0] += 118.0
                raise httpx.ConnectError("attempt 0 failed")
            # Attempt 1 consumes 0.8s of the remaining 1.0s budget -> 0.2s left (< 2s backoff).
            now[0] += 0.8
            raise httpx.ConnectError("attempt 1 failed")

    monkeypatch.setattr(mst.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(mst.time, "sleep", fake_sleep)
    monkeypatch.setattr(mst.httpx, "Client", SlowFailClient)

    result = json.loads(
        mst._call_container("http://localhost:32778", "Read", {"file_path": "/a"})
    )

    assert "error" in result
    assert "budget" in result["error"].lower() or "timeout" in result["error"].lower()
    # Attempt 0 got exact 120.0; after 118s + 1s sleep, attempt 1 got capped 1.0s.
    assert observed_timeouts == [120.0, 1.0]
    # Backoff 2s was skipped because only 0.2s remained (must never overshoot deadline).
    assert observed_sleeps == [1]
    assert now[0] - 1000.0 <= 120.0


def test_call_container_aborts_immediately_when_first_attempt_exhausts_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [500.0]
    observed_timeouts: list[float] = []
    observed_sleeps: list[float] = []

    monkeypatch.setattr(mst.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(mst.time, "sleep", lambda s: (observed_sleeps.append(s), now.__setitem__(0, now[0] + s)))

    class FullTimeoutClient:
        def __init__(self, timeout: float, **kwargs: object) -> None:
            observed_timeouts.append(timeout)

        def __enter__(self) -> FullTimeoutClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def post(self, endpoint: str, json: dict) -> object:
            now[0] += 120.0
            raise httpx.ConnectTimeout("connect timed out")

    monkeypatch.setattr(mst.httpx, "Client", FullTimeoutClient)

    result = json.loads(
        mst._call_container("http://localhost:32778", "Read", {"file_path": "/a"})
    )

    assert "error" in result
    assert observed_timeouts == [120.0]
    assert observed_sleeps == []
    assert now[0] - 500.0 == 120.0


def test_call_container_aborts_if_sleep_overshoots_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    observed_timeouts: list[float] = []
    observed_sleeps: list[float] = []

    monkeypatch.setattr(mst.time, "monotonic", lambda: now[0])

    def stalled_sleep(seconds: float) -> None:
        observed_sleeps.append(seconds)
        # Simulate severe host stall pushing monotonic clock past deadline.
        now[0] += 200.0

    monkeypatch.setattr(mst.time, "sleep", stalled_sleep)

    class TransientClient:
        def __init__(self, timeout: float, **kwargs: object) -> None:
            observed_timeouts.append(timeout)

        def __enter__(self) -> TransientClient:
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def post(self, endpoint: str, json: dict) -> object:
            raise httpx.ConnectError("transient")

    monkeypatch.setattr(mst.httpx, "Client", TransientClient)

    result = json.loads(
        mst._call_container("http://localhost:32778", "Read", {"file_path": "/a"})
    )

    assert "error" in result
    assert observed_timeouts == [120.0]
    assert observed_sleeps == [1]
