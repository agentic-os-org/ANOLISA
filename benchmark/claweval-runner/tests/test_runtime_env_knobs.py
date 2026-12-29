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

"""Regression tests for runtime environment tuning knobs in ce_runner."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ce_runner import _common, agent, batch_runner


def _setup_http_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_name: str) -> Path:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(json.dumps({"gateway": {"port": 18789, "auth": {"token": "tok"}}}), encoding="utf-8")
    sessions_dir = tmp_path / "agents" / agent_name / "sessions"
    sessions_dir.mkdir(parents=True)
    monkeypatch.setenv("OPENCLAW_CONFIG", str(cfg))
    return sessions_dir


def _make_stub_client(seen_reads: list[float | None], stream_fn):
    class _Client:
        def __init__(self, *, timeout: httpx.Timeout, **_kw: object) -> None:
            seen_reads.append(timeout.read)

        def __enter__(self): return self
        def __exit__(self, *_exc: object) -> bool: return False
        stream = staticmethod(stream_fn)
    return _Client


@pytest.mark.parametrize(
    ("raw", "expected", "warns"),
    [
        (None, 60.0, False), ("", 60.0, False), ("   ", 60.0, False),
        ("0.25", 0.25, False), (" 15.5 ", 15.5, False), ("1000000", 1_000_000.0, False),
        ("0", 60.0, True), ("-0.0", 60.0, True), ("-5", 60.0, True), ("nan", 60.0, True),
        ("inf", 60.0, True), ("-inf", 60.0, True), ("1e309", 60.0, True), ("1e20", 60.0, True),
        ("abc", 60.0, True),
    ],
)
def test_parse_positive_float_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    raw: str | None, expected: float, warns: bool,
) -> None:
    if raw is None:
        monkeypatch.delenv("CE_TEST_FLOAT", raising=False)
    else:
        monkeypatch.setenv("CE_TEST_FLOAT", raw)
    assert _common.parse_positive_float_env("CE_TEST_FLOAT", 60.0) == expected
    out = capsys.readouterr().out
    assert ("[WARNING]" in out and "CE_TEST_FLOAT" in out) is warns


@pytest.mark.parametrize(
    ("raw", "expected", "warns"),
    [
        (None, 5, False), ("", 5, False), ("   ", 5, False), ("0", 0, False), (" 3 ", 3, False),
        ("-1", 5, True), ("-42", 5, True), ("1.5", 5, True), ("nan", 5, True), ("abc", 5, True),
    ],
)
def test_parse_nonnegative_int_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    raw: str | None, expected: int, warns: bool,
) -> None:
    if raw is None:
        monkeypatch.delenv("CE_TEST_INT", raising=False)
    else:
        monkeypatch.setenv("CE_TEST_INT", raw)
    assert _common.parse_nonnegative_int_env("CE_TEST_INT", 5) == expected
    out = capsys.readouterr().out
    assert ("[WARNING]" in out and "CE_TEST_INT" in out) is warns


@pytest.mark.parametrize("bad_inactivity", ["0", "-5", "nan", "inf", "1e20"])
def test_multimodal_http_falls_back_on_invalid_inactivity_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_inactivity: str
) -> None:
    sessions_dir = _setup_http_env(tmp_path, monkeypatch, "claweval-m1")
    monkeypatch.setenv("CE_RUNNER_HTTP_INACTIVITY_S", bad_inactivity)
    monkeypatch.setenv("CE_RUNNER_HTTP_MAX_RETRIES", "0")
    seen_reads: list[float | None] = []

    @contextmanager
    def _stream(*_args: object, **_kwargs: object):
        (sessions_dir / "s1.jsonl").write_text("{}\n", encoding="utf-8")
        yield SimpleNamespace(
            headers={"content-type": "application/json"},
            raise_for_status=lambda: None,
            read=lambda: b'{"choices":[{"message":{"content":"ok"}}]}',
        )

    monkeypatch.setattr(agent.httpx, "Client", _make_stub_client(seen_reads, _stream))
    session_file = agent._run_first_turn_via_api("hi", [], [], 60, "claweval-m1", str(tmp_path))
    assert Path(session_file).name == "s1.jsonl"
    assert seen_reads == [120.0]


@pytest.mark.parametrize(("raw_retries", "expected_attempts"), [("-2", 6), ("-1", 6), ("0", 1)])
def test_multimodal_http_retry_env_never_skips_all_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_retries: str, expected_attempts: int
) -> None:
    _setup_http_env(tmp_path, monkeypatch, "claweval-m2")
    monkeypatch.setenv("CE_RUNNER_HTTP_MAX_RETRIES", raw_retries)
    monkeypatch.setenv("CE_RUNNER_HTTP_INACTIVITY_S", "500000")
    monkeypatch.setattr(agent.time, "sleep", lambda _s: None)
    seen_reads: list[float | None] = []

    def _stall(*_args: object, **_kwargs: object):
        raise httpx.ReadTimeout("stalled")

    monkeypatch.setattr(agent.httpx, "Client", _make_stub_client(seen_reads, _stall))
    assert agent._run_first_turn_via_api("hi", [], [], 600, "claweval-m2", str(tmp_path)) == ""
    assert len(seen_reads) == expected_attempts
    assert "http_timeout_after_" in agent.last_agent_error()
    assert all(t is not None and t <= _common.MAX_ENV_TIMEOUT_S for t in seen_reads)


@pytest.mark.parametrize(
    ("raw_interval", "expected"),
    [("0", 60.0), ("-5", 60.0), ("nan", 60.0), ("inf", 60.0), ("1e20", 60.0), ("12.5", 12.5)],
)
def test_batch_orphan_sweep_interval_rejects_busy_loop_and_overflow_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_interval: str, expected: float
) -> None:
    task_dir = tmp_path / "tasks" / "T001_demo"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text("task_id: T001\ntask_name: demo\n", encoding="utf-8")
    trace_dir = tmp_path / "trace"
    trace_dir.mkdir()
    monkeypatch.setenv("CE_RUNNER_SWEEP_INTERVAL", raw_interval)
    monkeypatch.setenv("JUDGE_API_KEY", "jk")
    monkeypatch.setenv("MODEL_API_KEY", "mk")
    waited_timeouts: list[float] = []

    class RecordingEvent(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            if timeout is not None:
                waited_timeouts.append(timeout)
                return True
            return super().wait(timeout)

    monkeypatch.setattr(batch_runner.threading, "Event", RecordingEvent)
    monkeypatch.setattr(batch_runner.time, "sleep", lambda _s: None)
    for name, fn in (
        ("make_trace_dir", lambda _p: str(trace_dir)), ("check_gateway", lambda _p: 18789),
        ("ensure_user_session_persistent", lambda: None), ("run_preflight_checks", lambda: (True, [])),
        ("find_missing_fixtures", lambda _d: {}), ("restart_gateway", lambda *_a, **_kw: True),
        ("stop_gateway", lambda *_a, **_kw: None), ("cleanup_mock_services", lambda: 0),
        ("kill_mcp_bridges", lambda *_a: 0), ("cleanup_parallel_workers", lambda *_a, **_kw: None),
        ("reap_orphan_agent_processes", lambda *_a, **_kw: None),
        ("setup_parallel_workers", lambda *_a, **_kw: {"task_slots": {}}),
    ):
        monkeypatch.setattr(batch_runner, name, fn)

    args = SimpleNamespace(
        tasks_dir=str(tmp_path / "tasks"), tasks_file=None, tasks_string=None, prefix=None,
        filter=None, tag=None, range=None, parallel=1, grade_parallel=1, chunk_size=1,
        config=None, timeout=30, trials=1, sandbox_image=None, trace_prefix="openclaw",
        skip_preflight=True, dry_run=False, resume_from=None, retry_failed=False,
    )
    batch_runner.run_batch(
        args,
        get_judge_config=lambda _c: {"api_key": "jk", "base_url": "http://j", "model": "jm"},
        get_model_config=lambda _c: {"api_key": "mk", "base_url": "http://m", "model_id": "mm"},
        get_user_agent_config=lambda _c: {},
        discover_tasks=lambda *_a, **_kw: [str(task_dir)],
    )
    assert waited_timeouts == [expected]
