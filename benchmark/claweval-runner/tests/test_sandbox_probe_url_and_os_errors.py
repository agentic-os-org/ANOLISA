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

"""Regression tests for sandbox probe URL and OS error handling."""

from __future__ import annotations

import pytest

from ce_runner import sandbox_helpers


class _Reply:
    def __init__(self, status_code=200, body=None, error=None):
        self.status_code, self._body, self._error, self.json_calls = status_code, body, error, 0

    def json(self):
        self.json_calls += 1
        if self._error is not None:
            raise self._error
        return self._body


def _wire(monkeypatch, replies):
    calls, sleeps = [], []
    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        reply = replies[len(calls) - 1]
        if isinstance(reply, BaseException):
            raise reply
        return reply
    monkeypatch.setattr(sandbox_helpers.httpx, "post", fake_post)
    monkeypatch.setattr(sandbox_helpers.time, "sleep", sleeps.append)
    return calls, sleeps


def test_probe_exec_real_malformed_url_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(sandbox_helpers.time, "sleep", sleeps.append)
    with pytest.raises(TimeoutError, match="after 2 attempts"):
        sandbox_helpers._probe_exec("http://[::1", max_attempts=2)
    assert sleeps == [1]


def test_probe_invalid_url_from_post_raises_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    error = sandbox_helpers.httpx.InvalidURL("Invalid port")
    calls, sleeps = _wire(monkeypatch, [error, error])
    with pytest.raises(TimeoutError, match="after 2 attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_invalid_url_recovers_on_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [sandbox_helpers.httpx.InvalidURL("bad"), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_invalid_url_single_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    error = sandbox_helpers.httpx.InvalidURL("bad")
    calls, sleeps = _wire(monkeypatch, [error])
    with pytest.raises(TimeoutError):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=1)
    assert len(calls) == 1 and sleeps == []


def test_probe_invalid_url_backoff_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    errors = [sandbox_helpers.httpx.InvalidURL("bad") for _ in range(6)]
    calls, sleeps = _wire(monkeypatch, errors)
    with pytest.raises(TimeoutError, match="after 6 attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=6)
    assert len(calls) == 6 and sleeps == [1, 2, 4, 4, 4]


def test_probe_timeout_error_reports_url_and_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    errors = [sandbox_helpers.httpx.InvalidURL("bad") for _ in range(3)]
    _wire(monkeypatch, errors)
    with pytest.raises(TimeoutError, match="http://127.0.0.1:18080.*after 3 attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=3)


def test_probe_permission_error_transport_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    error = PermissionError("denied")
    calls, sleeps = _wire(monkeypatch, [error, error])
    with pytest.raises(TimeoutError, match="after 2 attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_os_error_transport_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [OSError("socket read failed"), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_builtin_connection_error_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    error = ConnectionError("refused")
    calls, sleeps = _wire(monkeypatch, [error, error])
    with pytest.raises(TimeoutError):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_builtin_timeout_error_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    error = TimeoutError("socket timed out")
    calls, sleeps = _wire(monkeypatch, [error, error])
    with pytest.raises(TimeoutError, match="passed /health"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_http_connect_error_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    error = sandbox_helpers.httpx.ConnectError("refused")
    calls, sleeps = _wire(monkeypatch, [error, _Reply(body={"stdout": "ok"})])
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_http_read_timeout_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    error = sandbox_helpers.httpx.ReadTimeout("slow")
    calls, sleeps = _wire(monkeypatch, [error, _Reply(body={"stdout": "ok"})])
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_value_error_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, sleeps = _wire(monkeypatch, [ValueError("bad"), _Reply(body={"stdout": "ok"})])
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_non_retryable_type_error_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, sleeps = _wire(monkeypatch, [TypeError("bad call")])
    with pytest.raises(TypeError, match="bad call"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 1 and sleeps == []


def test_probe_mixed_transport_and_unreadable_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [sandbox_helpers.httpx.ConnectError("refused"), _Reply(error=RecursionError("deep")), sandbox_helpers.httpx.InvalidURL("bad"), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=4)
    assert len(calls) == 4 and sleeps == [1, 2, 4]


def test_probe_non_200_then_invalid_url_then_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(status_code=503, body={}), sandbox_helpers.httpx.InvalidURL("bad"), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=3)
    assert len(calls) == 3 and sleeps == [1, 2]


def test_is_retryable_probe_error_matrix() -> None:
    retryable = [sandbox_helpers.httpx.InvalidURL("bad"), RecursionError("deep"), OSError("io"), PermissionError("no"), ValueError("bad"), RuntimeError("read")]
    for error in retryable:
        if not sandbox_helpers._is_retryable_probe_error(error):
            raise AssertionError(type(error).__name__)
    assert not sandbox_helpers._is_retryable_probe_error(TypeError("bad"))


def test_probe_retry_delay_caps_attempts() -> None:
    backoff = (1, 2, 4, 4, 4)
    assert sandbox_helpers._probe_retry_delay(0, backoff) == 1
    assert sandbox_helpers._probe_retry_delay(2, backoff) == 4
    assert sandbox_helpers._probe_retry_delay(99, backoff) == 4


def test_probe_retry_delay_handles_empty_backoff() -> None:
    assert sandbox_helpers._probe_retry_delay(0, ()) == 0


def test_probe_non_200_body_is_not_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(status_code=503, error=RecursionError("deep")), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert replies[0].json_calls == 0 and len(calls) == 2 and sleeps == [1]
