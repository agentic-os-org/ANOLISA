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

"""Offline tests for wall-clock HTTP timeout budgeting in ce_runner.agent."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Iterator

import httpx
import pytest

from ce_runner import agent


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _SteppingStream(httpx.SyncByteStream):
    """Yield chunks while advancing a fake monotonic clock."""

    def __init__(self, clock: _FakeClock, steps: list[tuple[float, bytes]]) -> None:
        self._clock = clock
        self._steps = steps
        self.pulled = 0
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        for dt, chunk in self._steps:
            self.pulled += 1
            self._clock.now += dt
            yield chunk

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def gateway_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, _FakeClock]:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(
        json.dumps({"gateway": {"port": 18789, "auth": {"token": "offline"}}}),
        encoding="utf-8",
    )
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    clock = _FakeClock()
    monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(cfg))
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(sessions))
    monkeypatch.setattr(agent, "_tls", threading.local())
    monkeypatch.setattr(agent.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(agent.time, "sleep", clock.sleep)
    monkeypatch.delenv("CE_RUNNER_HTTP_INACTIVITY_S", raising=False)
    monkeypatch.delenv("CE_RUNNER_HTTP_MAX_RETRIES", raising=False)
    return sessions, clock


@pytest.mark.parametrize(
    ("timeout_s", "expected"),
    [(5, (5.0, 5.0, 5.0, 5.0)), (2.5, (2.5, 2.5, 2.5, 2.5)), (20, (20.0, 20.0, 20.0, 5.0))],
)
def test_small_timeout_caps_all_httpx_timeout_components(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gateway_env: tuple[Path, _FakeClock],
    timeout_s: int | float,
    expected: tuple[float, float, float, float],
) -> None:
    sessions, _clock = gateway_env
    seen: list[httpx.Timeout] = []
    real_client = httpx.Client

    def handler(_request: httpx.Request) -> httpx.Response:
        (sessions / "ok.jsonl").write_text("ok\n", encoding="utf-8")
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    def fake_client(**kwargs):
        seen.append(kwargs["timeout"])
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(agent.httpx, "Client", fake_client)
    assert agent._run_first_turn_via_api("hi", [], [], timeout_s, None, str(tmp_path)) == str(
        sessions / "ok.jsonl"
    )
    assert agent.last_agent_error() == ""
    assert len(seen) == 1
    t = seen[0]
    assert (t.connect, t.read, t.write, t.pool) == expected


def test_retry_attempts_shrink_timeout_to_remaining_wall_clock_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gateway_env: tuple[Path, _FakeClock]
) -> None:
    _sessions, clock = gateway_env
    monkeypatch.setenv("CE_RUNNER_HTTP_MAX_RETRIES", "3")
    monkeypatch.setenv("CE_RUNNER_HTTP_INACTIVITY_S", "120")

    seen: list[tuple[float, float, float, float]] = []
    durations = [15.0, 3.0]
    real_client = httpx.Client

    def handler(_request: httpx.Request) -> httpx.Response:
        clock.now += durations.pop(0)
        raise httpx.ReadTimeout("stalled")

    def fake_client(**kwargs):
        t = kwargs["timeout"]
        seen.append((t.connect, t.read, t.write, t.pool))
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(agent.httpx, "Client", fake_client)
    assert agent._run_first_turn_via_api("hi", [], [], 20, None, str(tmp_path)) == ""
    assert agent.last_agent_error().startswith("http_timeout_after_")
    assert seen == [(20.0, 20.0, 20.0, 5.0), (3.0, 3.0, 3.0, 3.0)]
    assert clock.sleeps == [2]


def test_zero_and_expired_deadline_abort_before_http_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gateway_env: tuple[Path, _FakeClock]
) -> None:
    _sessions, clock = gateway_env
    calls = 0

    def fail_client(**_kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("httpx.Client must not be constructed")

    monkeypatch.setattr(agent.httpx, "Client", fail_client)
    assert agent._run_first_turn_via_api("hi", [], [], 0, None, str(tmp_path)) == ""
    assert agent.last_agent_error().startswith("http_wall_clock_timeout_")
    assert calls == 0

    orig_snapshot = agent.SessionSnapshot

    def slow_snapshot(path: Path):
        clock.now += 10.0
        return orig_snapshot(path)

    monkeypatch.setattr(agent, "SessionSnapshot", slow_snapshot)
    assert agent._run_first_turn_via_api("hi", [], [], 5, None, str(tmp_path)) == ""
    assert agent.last_agent_error().startswith("http_wall_clock_timeout_")
    assert calls == 0


@pytest.mark.parametrize(
    "bad_timeout",
    [True, False, None, "10", [], float("nan"), float("inf"), float("-inf"), 10**400],
)
def test_invalid_timeout_rejected_before_http_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gateway_env: tuple[Path, _FakeClock],
    bad_timeout: object,
) -> None:
    calls = 0

    def fail_client(**_kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("httpx.Client must not be constructed")

    monkeypatch.setattr(agent.httpx, "Client", fail_client)
    with pytest.raises(ValueError, match="timeout"):
        agent._run_first_turn_via_api("hi", [], [], bad_timeout, None, str(tmp_path))  # type: ignore[arg-type]
    assert calls == 0


def test_completion_error_aborts_trickling_stream_past_deadline(
    gateway_env: tuple[Path, _FakeClock],
) -> None:
    _sessions, clock = gateway_env
    stream = _SteppingStream(
        clock,
        [(3.0, b": ping\n\n"), (3.0, b": ping\n\n"), (3.0, b": ping\n\n"), (1.0, b"data: [DONE]\n\n")],
    )
    resp = httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)
    assert agent._completion_error(resp, deadline=clock.now + 5.0) == "http_wall_clock_timeout"
    assert stream.pulled == 2
    assert stream.closed is True

    expired = _SteppingStream(clock, [(1.0, b"data: [DONE]\n\n")])
    resp2 = httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=expired)
    assert agent._completion_error(resp2, deadline=clock.now) == "http_wall_clock_timeout"
    assert expired.pulled == 0


@pytest.mark.parametrize(
    ("steps", "expected_ok", "expected_err", "expected_pulled"),
    [
        ([(2.0, b": ping\n\n"), (4.0, b": ping\n\n"), (2.0, b"data: [DONE]\n\n")], False, "http_wall_clock_timeout", 2),
        ([(6.0, b'data: {"error":{"message":"boom"}}\n\n'), (1.0, b"data: [DONE]\n\n")], False, "http_stream_error", 1),
        ([(7.0, b"data: [DONE]\n\n")], True, "", 1),
    ],
)
def test_first_turn_api_streaming_deadline_outcomes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gateway_env: tuple[Path, _FakeClock],
    steps: list[tuple[float, bytes]],
    expected_ok: bool,
    expected_err: str,
    expected_pulled: int,
) -> None:
    sessions, clock = gateway_env
    stream = _SteppingStream(clock, steps)
    real_client = httpx.Client

    def handler(_request: httpx.Request) -> httpx.Response:
        (sessions / "turn.jsonl").write_text("answer\n", encoding="utf-8")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    monkeypatch.setattr(
        agent.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)
    )
    out = agent._run_first_turn_via_api("hi", [], [], 5, None, str(tmp_path))
    assert stream.pulled == expected_pulled
    assert out == (str(sessions / "turn.jsonl") if expected_ok else "")
    assert agent.last_agent_error() == expected_err
