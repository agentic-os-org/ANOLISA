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

"""Regression tests for retryable sandbox /exec probe failures."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import sandbox_helpers


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        body: object = None,
        json_error: BaseException | None = None,
    ):
        self.status_code = status_code
        self._body = body
        self._json_error = json_error

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._body


def _wire_post(monkeypatch: pytest.MonkeyPatch, replies: list):
    calls: list[tuple[str, dict]] = []
    sleeps: list[float] = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        reply = replies[len(calls) - 1]
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr(sandbox_helpers.httpx, "post", fake_post)
    monkeypatch.setattr(sandbox_helpers.time, "sleep", sleeps.append)
    return calls, sleeps


def test_probe_retries_recursion_error_from_transport_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replies = [
        RecursionError("maximum recursion depth exceeded"),
        _FakeResponse(body={"stdout": "ok\n", "exit_code": 0}),
    ]
    calls, sleeps = _wire_post(monkeypatch, replies)

    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)

    assert len(calls) == 2
    assert sleeps == [1]


@pytest.mark.parametrize(
    "error",
    [
        PermissionError("denied"),
        ValueError("Expecting value"),
    ],
)
def test_probe_retries_json_error_then_succeeds(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    replies = [
        _FakeResponse(json_error=error),
        _FakeResponse(body={"stdout": "ok"}),
    ]
    calls, sleeps = _wire_post(monkeypatch, replies)

    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)

    assert len(calls) == 2
    assert sleeps == [1]


def test_probe_single_attempt_raises_without_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replies = [_FakeResponse(status_code=503, body={"stdout": "ok"})]
    calls, sleeps = _wire_post(monkeypatch, replies)

    with pytest.raises(TimeoutError, match="after 1 attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=1)

    assert len(calls) == 1
    assert sleeps == []


def test_probe_propagates_non_retryable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replies = [RuntimeError("unexpected")]
    calls, sleeps = _wire_post(monkeypatch, replies)

    with pytest.raises(RuntimeError, match="unexpected"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)

    assert len(calls) == 1
    assert sleeps == []


def test_probe_retries_invalid_url_from_real_httpx_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(sandbox_helpers.time, "sleep", sleeps.append)

    with pytest.raises(TimeoutError, match="after 2 attempts"):
        sandbox_helpers._probe_exec("http://[::1", max_attempts=2)

    assert sleeps == [1]


def test_probe_response_succeeded_handles_status_and_json_errors() -> None:
    assert sandbox_helpers._probe_response_succeeded(
        _FakeResponse(status_code=500, body={"stdout": "ok"})
    ) is False
    for error in (
        OSError("read failed"),
        PermissionError("denied"),
        ValueError("Expecting value"),
        RecursionError("deep"),
    ):
        assert sandbox_helpers._probe_response_succeeded(
            _FakeResponse(json_error=error)
        ) is False
    assert sandbox_helpers._probe_response_succeeded(
        _FakeResponse(body=["not", "a", "dict"])
    ) is False
    assert sandbox_helpers._probe_response_succeeded(
        _FakeResponse(body={"stdout": "ok", "exit_code": 0})
    ) is True


def test_probe_response_succeeded_honors_stdout_and_exit_code() -> None:
    cases = [
        ({"stdout": "ok"}, True),
        ({"stdout": "ok\n"}, True),
        ({"stdout": "  ok  "}, True),
        ({"stdout": "   "}, False),
        ({"stdout": "ok", "exit_code": 1}, False),
        ({"stdout": "ok", "exit_code": False}, False),
        ({"stdout": "ok", "exit_code": None}, False),
        ({"stdout": "ok", "exit_code": "0"}, False),
        ({"stdout": "not ok"}, False),
        ({"stdout": 123}, False),
    ]
    for body, expected in cases:
        assert sandbox_helpers._probe_response_succeeded(
            _FakeResponse(body=body)
        ) is expected
