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

"""Regression tests for retryable sandbox /exec readiness probe failures."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import sandbox_helpers


class _Reply:
    def __init__(
        self,
        status_code: int = 200,
        body: object = None,
        error: BaseException | None = None,
    ):
        self.status_code = status_code
        self._body = body
        self._error = error

    def json(self):
        if self._error is not None:
            raise self._error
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


def test_probe_exec_retries_recursion_error_and_invalid_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replies = [
        _Reply(error=RecursionError("maximum recursion depth exceeded")),
        sandbox_helpers.httpx.InvalidURL("Invalid port"),
        _Reply(body={"stdout": "ok", "exit_code": 0}),
    ]
    calls, sleeps = _wire_post(monkeypatch, replies)

    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=3)

    assert len(calls) == 3
    assert calls[0][0] == "http://127.0.0.1:18080/exec"
    assert calls[0][1]["json"] == {"command": "echo ok", "timeout_seconds": 5}
    assert sleeps == [1, 2]


@pytest.mark.parametrize("error", [OSError("read failed"), PermissionError("denied")])
def test_probe_exec_retries_unreadable_reply_bodies_until_timeout(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    calls, sleeps = _wire_post(monkeypatch, [_Reply(error=error), _Reply(error=error)])

    with pytest.raises(TimeoutError, match="after 2 attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)

    assert len(calls) == 2
    assert sleeps == [1]


def test_probe_exec_retries_transport_errors_and_non_200_replies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replies = [
        sandbox_helpers.httpx.ConnectError("refused"),
        _Reply(status_code=503, body={}),
        _Reply(body={"stdout": "ok\n"}),
    ]
    calls, sleeps = _wire_post(monkeypatch, replies)

    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=3)

    assert len(calls) == 3
    assert sleeps == [1, 2]


def test_probe_exec_keeps_explicit_failure_and_stdout_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, sleeps = _wire_post(
        monkeypatch,
        [_Reply(body={"stdout": "ok", "exit_code": 1}), _Reply(body={"stdout": "no"})],
    )

    with pytest.raises(TimeoutError, match="after 2 attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=2)

    assert len(calls) == 2
    assert sleeps == [1]


def test_probe_exec_rejects_non_positive_attempts() -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=0)


def test_probe_exec_accepts_stdout_only_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, sleeps = _wire_post(monkeypatch, [_Reply(body={"stdout": "ok"})])

    sandbox_helpers._probe_exec("http://127.0.0.1:18080", max_attempts=1)

    assert len(calls) == 1
    assert sleeps == []
