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

"""Regression tests for unreadable sandbox /exec probe replies."""

from __future__ import annotations

import pytest

from ce_runner import sandbox_helpers


class _Reply:
    def __init__(self, status_code=200, body=None, error=None):
        self.status_code, self._body, self._error = status_code, body, error

    def json(self):
        if self._error is not None:
            raise self._error
        return self._body


class _BrokenJson:
    status_code = 200
    def __init__(self, error):
        self._error = error
    @property
    def json(self):
        raise self._error


class _BrokenStatus:
    @property
    def status_code(self):
        raise PermissionError("status unavailable")
    def json(self):
        return {"stdout": "ok"}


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


def test_probe_retries_recursion_error_until_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(error=RecursionError("deep")) for _ in range(2)]
    calls, sleeps = _wire(monkeypatch, replies)
    with pytest.raises(TimeoutError, match="after 2 attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_recovers_after_recursion_error(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(error=RecursionError("deep")), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_retries_os_error_body(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, sleeps = _wire(monkeypatch, [_Reply(error=OSError("read failed"))] * 2)
    with pytest.raises(TimeoutError):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_retries_permission_error_body(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(error=PermissionError("denied")) for _ in range(3)]
    calls, sleeps = _wire(monkeypatch, replies)
    with pytest.raises(TimeoutError, match="after 3 attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=3)
    assert len(calls) == 3 and sleeps == [1, 2]


def test_probe_retries_runtime_error_body(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(error=RuntimeError("body read failed")), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_retries_json_property_os_error(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_BrokenJson(OSError("unreadable body")), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_retries_status_code_os_error(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_BrokenStatus(), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_recursion_on_json_property_access(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_BrokenJson(RecursionError("nested")), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_backoff_schedule_with_recursion_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(error=RecursionError("deep")) for _ in range(6)]
    calls, sleeps = _wire(monkeypatch, replies)
    with pytest.raises(TimeoutError, match="after 6 attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=6)
    assert len(calls) == 6 and sleeps == [1, 2, 4, 4, 4]


def test_probe_single_attempt_recursion_raises_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, sleeps = _wire(monkeypatch, [_Reply(error=RecursionError("deep"))])
    with pytest.raises(TimeoutError, match="after 1 attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=1)
    assert len(calls) == 1 and sleeps == []


def test_probe_mixed_unreadable_replies_then_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(error=RecursionError("deep")), _Reply(error=PermissionError("denied")), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=3)
    assert len(calls) == 3 and sleeps == [1, 2]


def test_probe_non_dict_json_body_is_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(body=["not", "a", "dict"]), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_none_json_body_is_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(body=None), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_missing_stdout_is_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(body={"exit_code": 0}), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_stdout_whitespace_ok_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, sleeps = _wire(monkeypatch, [_Reply(body={"stdout": " ok\n"})])
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=1)
    assert len(calls) == 1 and sleeps == []


def test_probe_explicit_nonzero_exit_code_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(body={"stdout": "ok", "exit_code": 1}), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_bool_exit_code_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [_Reply(body={"stdout": "ok", "exit_code": True}), _Reply(body={"stdout": "ok"})]
    calls, sleeps = _wire(monkeypatch, replies)
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)
    assert len(calls) == 2 and sleeps == [1]


def test_probe_exit_code_zero_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, sleeps = _wire(monkeypatch, [_Reply(body={"stdout": "ok", "exit_code": 0})])
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=1)
    assert len(calls) == 1 and sleeps == []


def test_probe_max_attempts_zero_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, sleeps = _wire(monkeypatch, [])
    with pytest.raises(ValueError, match="max_attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=0)
    assert calls == [] and sleeps == []


def test_probe_request_endpoint_and_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, _ = _wire(monkeypatch, [_Reply(body={"stdout": "ok"})])
    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=1)
    for url, kwargs in calls:
        if url != "http://127.0.0.1:18080/exec" or kwargs["json"] != {"command": "echo ok", "timeout_seconds": 5}:
            raise AssertionError((url, kwargs))
