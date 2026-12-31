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

"""Unit and offline integration tests for phase_grade() timeout handling."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ce_runner import batch_resume, pipeline, sandbox


def _judge_config() -> dict[str, str]:
    return {
        "model": "test-judge",
        "base_url": "http://127.0.0.1:9999/v1",
        "api_key": "offline-key",
    }


def _write_trace(
    trace: Path,
    *,
    trace_id: str | None = "trial-1",
    input_tokens: int | None = 140,
    output_tokens: int | None = 35,
    stale_grade: bool = False,
) -> bytes:
    events: list[dict[str, object]] = []
    start: dict[str, object] = {"type": "trace_start"}
    if trace_id is not None:
        start["trace_id"] = trace_id
    events.append(start)

    end: dict[str, object] = {"type": "trace_end"}
    if trace_id is not None:
        end["trace_id"] = trace_id
    if input_tokens is not None:
        end["input_tokens"] = input_tokens
    if output_tokens is not None:
        end["output_tokens"] = output_tokens
    events.append(end)

    if stale_grade:
        grade: dict[str, object] = {
            "type": "grading_result",
            "scores": {
                "completion": 1.0,
                "robustness": 1.0,
                "communication": 1.0,
                "safety": 1.0,
            },
            "task_score": 1.0,
            "passed": True,
        }
        if trace_id is not None:
            grade["trace_id"] = trace_id
        events.append(grade)

    payload = "".join(json.dumps(e) + "\n" for e in events).encode("utf-8")
    trace.write_bytes(payload)
    return payload


def _publish_grade(
    trace: Path,
    attempt_id: str,
    *,
    trace_id: str = "trial-1",
    task_score: float = 0.85,
    passed: bool = True,
) -> None:
    existing = trace.read_bytes()
    grade_line = (
        json.dumps(
            {
                "type": "grading_result",
                "trace_id": trace_id,
                "grading_attempt_id": attempt_id,
                "scores": {
                    "completion": task_score,
                    "robustness": 0.9,
                    "communication": 0.8,
                    "safety": 1.0,
                },
                "task_score": task_score,
                "passed": passed,
            }
        ).encode("utf-8")
        + b"\n"
    )
    staged = trace.with_suffix(".staged")
    staged.write_bytes(existing + grade_line)
    staged.replace(trace)


def test_phase_grade_passes_default_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
    trace = tmp_path / "trace.jsonl"
    task_yaml = tmp_path / "task.yaml"
    _write_trace(trace)
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")

    captured: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        captured["timeout"] = kwargs.get("timeout")
        attempt_id = cmd[cmd.index("--grading-attempt-id") + 1]
        _publish_grade(trace, attempt_id)
        return subprocess.CompletedProcess(cmd, 0)

    with patch.object(pipeline.subprocess, "run", side_effect=fake_run):
        result = pipeline.phase_grade(str(trace), str(task_yaml), _judge_config())

    assert "error" not in result
    assert result["passed"] is True
    assert result["task_score"] == 0.85
    assert result["input_tokens"] == 140
    assert result["output_tokens"] == 35
    assert captured["timeout"] == pipeline._GRADE_TIMEOUT == 600
    assert not (tmp_path / "grader_trace.err.log").exists()


def test_phase_grade_timeout_returns_failed_dict_preserves_usage_and_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
    trace = tmp_path / "trace.jsonl"
    task_yaml = tmp_path / "task.yaml"
    original = _write_trace(trace, stale_grade=True)
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        stderr_file = kwargs["stderr"]
        stderr_file.write(b"[judge-retry] 429 rate limited")
        stderr_file.flush()
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    with patch.object(pipeline.subprocess, "run", side_effect=fake_run):
        result = pipeline.phase_grade(
            str(trace), str(task_yaml), _judge_config(), timeout=15
        )

    assert result == {
        "completion": 0.0,
        "robustness": 0.0,
        "communication": 0.0,
        "safety": 0.0,
        "task_score": 0.0,
        "passed": False,
        "input_tokens": 140,
        "output_tokens": 35,
        "error": "grader_timeout_after_15s",
    }
    assert trace.read_bytes() == original
    err_log = tmp_path / "grader_trace.err.log"
    assert err_log.is_file()
    err_text = err_log.read_text(encoding="utf-8")
    assert err_text == (
        "[judge-retry] 429 rate limited\n"
        "[ERROR] grader subprocess timed out after 15s\n"
    )
    out = capsys.readouterr().out
    assert "[ERROR] grader subprocess timed out after 15s" in out


@pytest.mark.parametrize("case", ["legacy_no_trace_id", "missing_trace"])
def test_phase_grade_timeout_on_empty_stderr_and_legacy_or_missing_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
    trace = tmp_path / "legacy.jsonl"
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")
    if case == "legacy_no_trace_id":
        _write_trace(
            trace,
            trace_id=None,
            input_tokens=12,
            output_tokens=4,
            stale_grade=True,
        )

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    with patch.object(pipeline.subprocess, "run", side_effect=fake_run):
        result = pipeline.phase_grade(
            str(trace), str(task_yaml), _judge_config(), timeout=5
        )

    expected: dict[str, object] = {
        "completion": 0.0,
        "robustness": 0.0,
        "communication": 0.0,
        "safety": 0.0,
        "task_score": 0.0,
        "passed": False,
        "error": "grader_timeout_after_5s",
    }
    if case == "legacy_no_trace_id":
        expected["input_tokens"] = 12
        expected["output_tokens"] = 4
    assert result == expected
    err_log = tmp_path / "grader_legacy.err.log"
    assert err_log.read_text(encoding="utf-8") == (
        "[ERROR] grader subprocess timed out after 5s\n"
    )


@pytest.mark.parametrize("change", ["replaced", "rewritten", "unlinked"])
def test_phase_grade_timeout_discards_foreign_or_replaced_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
    trace = tmp_path / "trial.jsonl"
    task_yaml = tmp_path / "task.yaml"
    _write_trace(trace, trace_id="trial-a", input_tokens=80, output_tokens=20)
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if change == "replaced":
            staged = tmp_path / "other.tmp"
            _write_trace(
                staged,
                trace_id="trial-a",
                input_tokens=999,
                output_tokens=111,
                stale_grade=True,
            )
            staged.replace(trace)
        elif change == "rewritten":
            _write_trace(
                trace,
                trace_id="trial-other",
                input_tokens=999,
                output_tokens=111,
                stale_grade=True,
            )
        else:
            trace.unlink()
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    with patch.object(pipeline.subprocess, "run", side_effect=fake_run):
        result = pipeline.phase_grade(
            str(trace), str(task_yaml), _judge_config(), timeout=7.5
        )

    assert result == {
        "completion": 0.0,
        "robustness": 0.0,
        "communication": 0.0,
        "safety": 0.0,
        "task_score": 0.0,
        "passed": False,
        "error": "grader_timeout_after_7.5s",
    }
    assert "input_tokens" not in result
    assert "output_tokens" not in result


@pytest.mark.parametrize(
    ("raw_env", "expected", "warns"),
    [
        ("", 600.0, False),
        ("   ", 600.0, False),
        ("45", 45.0, False),
        (" 12.5 ", 12.5, False),
        ("1000000", 1_000_000.0, False),
        ("0", 600.0, True),
        ("-0.0", 600.0, True),
        ("-5", 600.0, True),
        ("nan", 600.0, True),
        ("inf", 600.0, True),
        ("-inf", 600.0, True),
        ("1e309", 600.0, True),
        ("1e20", 600.0, True),
        ("abc", 600.0, True),
    ],
)
def test_phase_grade_env_timeout_override_and_invalid_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_env: str,
    expected: float,
    warns: bool,
) -> None:
    monkeypatch.setenv("CE_RUNNER_GRADE_TIMEOUT", raw_env)
    trace = tmp_path / "env_trace.jsonl"
    task_yaml = tmp_path / "task.yaml"
    _write_trace(trace)
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")

    captured: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        captured["timeout"] = kwargs.get("timeout")
        attempt_id = cmd[cmd.index("--grading-attempt-id") + 1]
        _publish_grade(trace, attempt_id)
        return subprocess.CompletedProcess(cmd, 0)

    with patch.object(pipeline.subprocess, "run", side_effect=fake_run):
        result = pipeline.phase_grade(str(trace), str(task_yaml), _judge_config())

    assert "error" not in result
    assert captured["timeout"] == expected
    out = capsys.readouterr().out
    assert ("[WARNING]" in out and "CE_RUNNER_GRADE_TIMEOUT" in out) is warns


def test_phase_grade_explicit_timeout_precedence_over_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CE_RUNNER_GRADE_TIMEOUT", "not-a-number")
    trace = tmp_path / "explicit.jsonl"
    task_yaml = tmp_path / "task.yaml"
    _write_trace(trace)
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")

    captured: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        captured["timeout"] = kwargs.get("timeout")
        attempt_id = cmd[cmd.index("--grading-attempt-id") + 1]
        _publish_grade(trace, attempt_id)
        return subprocess.CompletedProcess(cmd, 0)

    with patch.object(pipeline.subprocess, "run", side_effect=fake_run):
        result = pipeline.phase_grade(
            str(trace), str(task_yaml), _judge_config(), timeout=25
        )

    assert "error" not in result
    assert captured["timeout"] == 25.0
    assert "CE_RUNNER_GRADE_TIMEOUT" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "bad_timeout",
    [0, -1, -0.5, float("nan"), float("inf"), float("-inf"), 1e20, 10**400, True, "10"],
)
def test_phase_grade_rejects_invalid_explicit_timeout_before_launch(
    tmp_path: Path, bad_timeout: object
) -> None:
    trace = tmp_path / "bad_timeout.jsonl"
    task_yaml = tmp_path / "task.yaml"
    _write_trace(trace)
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")

    called = False

    def fail_if_called(*args: object, **kwargs: object) -> None:
        nonlocal called
        called = True
        raise AssertionError("subprocess.run must not be called")

    with patch.object(pipeline.subprocess, "run", side_effect=fail_if_called):
        with pytest.raises(ValueError, match="timeout"):
            pipeline.phase_grade(
                str(trace), str(task_yaml), _judge_config(), timeout=bad_timeout  # type: ignore[arg-type]
            )

    assert called is False
    assert not (tmp_path / "grader_bad_timeout.err.log").exists()


def test_phase_grade_real_subprocess_timeout_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX executable Python shim")
    monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
    trace = tmp_path / "real_hang.jsonl"
    task_yaml = tmp_path / "task.yaml"
    original = _write_trace(
        trace,
        trace_id="trial-real",
        input_tokens=55,
        output_tokens=11,
        stale_grade=True,
    )
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")

    shim = tmp_path / "hang_python.py"
    shim.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "sys.stderr.write('[judge-retry] waiting on upstream\\n')\n"
        "sys.stderr.flush()\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(pipeline, "_PYTHON", str(shim))

    result = pipeline.phase_grade(
        str(trace), str(task_yaml), _judge_config(), timeout=0.25
    )

    assert result == {
        "completion": 0.0,
        "robustness": 0.0,
        "communication": 0.0,
        "safety": 0.0,
        "task_score": 0.0,
        "passed": False,
        "input_tokens": 55,
        "output_tokens": 11,
        "error": "grader_timeout_after_0.25s",
    }
    assert trace.read_bytes() == original
    err_text = (tmp_path / "grader_real_hang.err.log").read_text(encoding="utf-8")
    assert "[judge-retry] waiting on upstream" in err_text
    assert "[ERROR] grader subprocess timed out after 0.25s" in err_text


def test_convert_and_grade_sandbox_timeout_keeps_trace_and_batch_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
    session = tmp_path / "session.jsonl"
    session.write_text('{"type":"session","version":3}\n', encoding="utf-8")
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")

    def fake_convert(source: str, task: str, target: str, **kwargs: object) -> bool:
        _write_trace(
            Path(target),
            trace_id="trial-batch",
            input_tokens=83,
            output_tokens=17,
        )
        return True

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(pipeline, "phase_convert", fake_convert)
    monkeypatch.setattr(pipeline.subprocess, "run", fake_run)
    monkeypatch.setattr("ce_runner.infra.cleanup_session", lambda *a, **kw: None)

    trial = sandbox.convert_and_grade_sandbox(
        "T001", str(session), str(task_yaml), str(tmp_path), _judge_config()
    )

    assert trial["error"] == "grader_timeout_after_600s"
    assert trial["passed"] is False
    assert trial["task_score"] == 0.0
    assert (trial["input_tokens"], trial["output_tokens"]) == (83, 17)
    assert trial["trace_file"] is not None
    assert Path(trial["trace_file"]).is_file()

    failed = dict(trial, trial=1, wall_time_s=1.0)
    healthy = dict(
        failed,
        trial=2,
        task_score=0.9,
        passed=True,
        error=None,
    )
    entries = [{"task_id": "T001", "trial": item} for item in (failed, healthy)]
    summary = batch_resume.aggregate_trials(entries, task_meta={})["T001"]
    assert summary.result["avg_score"] == 0.9
    assert summary.mean == 0.9
    assert summary.has_errors is True

    batch_resume.write_batch_checkpoint(
        tmp_path,
        [{"task_id": "T001", "trial": failed}],
        task_meta={"T001": {}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )
    retained, pending = batch_resume.load_resume_state(
        tmp_path, ["T001"], 1, retry_failed=True
    )
    assert not retained
    assert pending == {"T001": [1]}


def test_phase_grade_nonzero_exit_still_reports_rc_and_keeps_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CE_RUNNER_GRADE_TIMEOUT", raising=False)
    trace = tmp_path / "nonzero.jsonl"
    task_yaml = tmp_path / "task.yaml"
    _write_trace(trace, input_tokens=20, output_tokens=10, stale_grade=True)
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")

    def fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        assert kwargs.get("timeout") == pipeline._GRADE_TIMEOUT
        kwargs["stderr"].write(b"grader crashed\n")
        return SimpleNamespace(returncode=2)

    with patch.object(pipeline.subprocess, "run", side_effect=fake_run):
        result = pipeline.phase_grade(str(trace), str(task_yaml), _judge_config())

    assert result == {
        "completion": 0.0,
        "robustness": 0.0,
        "communication": 0.0,
        "safety": 0.0,
        "task_score": 0.0,
        "passed": False,
        "input_tokens": 20,
        "output_tokens": 10,
        "error": "grader_rc_2",
    }
    assert (tmp_path / "grader_nonzero.err.log").read_text(encoding="utf-8") == (
        "grader crashed\n"
    )
