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

"""Isolate the external grader to verify the failure marker and the score
denominator of the real batch aggregation.
"""

import importlib.util
import io
import json
import os
import sys
import types
from pathlib import Path
from typing import Any

import pytest

RUNNER = Path(__file__).parents[1] / "src" / "ce_runner"


@pytest.fixture
def pipeline(monkeypatch: pytest.MonkeyPatch) -> Any:
    # Substitute only the module initialisation dependencies; the complete
    # phase_grade still executes from the real source file.
    package = types.ModuleType("ce_runner")
    package.__path__ = [str(RUNNER)]
    common = types.ModuleType("ce_runner._common")
    common._PYTHON = sys.executable
    common.log = lambda *args: None
    monkeypatch.setitem(sys.modules, "ce_runner", package)
    monkeypatch.setitem(sys.modules, "ce_runner._common", common)
    spec = importlib.util.spec_from_file_location("ce_runner.pipeline", RUNNER / "pipeline.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _grade(
    pipeline: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    returncode: int,
    score: float | None = None,
) -> dict[str, Any]:
    trace = tmp_path / "fixture.jsonl"
    trace.write_text('{"type":"trace_start"}\n', encoding="utf-8")

    def run(cmd: list[str], **kwargs: Any) -> Any:
        if score is not None:
            staged = trace.with_suffix(".tmp")
            with staged.open("w", encoding="utf-8") as stream:
                stream.write(trace.read_text(encoding="utf-8"))
                stream.write(
                    json.dumps(
                        {
                            "type": "grading_result",
                            "grading_attempt_id": cmd[cmd.index("--grading-attempt-id") + 1],
                            "scores": {
                                "completion": score,
                                "robustness": score,
                                "communication": score,
                                "safety": 1.0,
                            },
                            "task_score": score,
                            "passed": score >= 0.75,
                        }
                    )
                    + "\n"
                )
            staged.replace(trace)
        if returncode:
            kwargs["stderr"].write(b"fixture grader failure\n")
        return types.SimpleNamespace(returncode=returncode)

    monkeypatch.setattr(pipeline.subprocess, "run", run)
    return pipeline.phase_grade(
        str(trace),
        "fixture.yaml",
        {
            "model": "fixture-judge",
            "base_url": "",
            "api_key": "fixture-only",
        },
    )


@pytest.mark.parametrize("returncode", [1, -9])
def test_grader_crash_without_a_result_is_an_error(
    pipeline: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    returncode: int,
) -> None:
    result = _grade(pipeline, monkeypatch, tmp_path, returncode)
    assert result.get("error") == f"grader_rc_{returncode}"
    assert result["passed"] is False
    assert (tmp_path / "grader_fixture.err.log").read_bytes() == b"fixture grader failure\n"


@pytest.mark.parametrize("score", [0.0, 0.9])
def test_successfully_graded_zero_and_positive_scores_remain_authoritative(
    pipeline: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    score: float,
) -> None:
    result = _grade(pipeline, monkeypatch, tmp_path, 0, score)
    assert not result.get("error")
    assert result["task_score"] == score
    assert result["passed"] is (score >= 0.75)


@pytest.mark.parametrize(
    ("returncode", "error"), [(0, "grader_result_unavailable"), (1, "grader_rc_1")]
)
def test_interrupted_read_discards_grade_but_keeps_usage(
    pipeline: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    error: str,
) -> None:
    trace = tmp_path / "trial.jsonl"
    original = (
        b'{"type":"trace_start","trace_id":"a"}\n'
        b'{"type":"trace_end","input_tokens":0,"output_tokens":7}\n'
    )
    trace.write_bytes(original)

    def run(cmd: list[str], **kwargs: Any) -> Any:
        attempt = cmd[cmd.index("--grading-attempt-id") + 1]
        grade = {"type": "grading_result", "grading_attempt_id": attempt}
        first = dict(grade, passed=True, task_score=1, scores={"completion": 1})
        last = dict(grade, passed=False, task_score=0)
        prefix = original + json.dumps(first).encode() + b"\n"
        staged = trace.with_suffix(".tmp")
        staged.write_bytes(prefix + json.dumps(last).encode() + b"\n")
        staged.replace(trace)

        class InterruptedTrace(io.FileIO):
            def __next__(self) -> bytes:
                if self.tell() == len(prefix):
                    raise OSError("read failed before replacement grade")
                return super().__next__()

        monkeypatch.setattr(pipeline, "open", InterruptedTrace, raising=False)
        return types.SimpleNamespace(returncode=returncode)

    monkeypatch.setattr(pipeline.subprocess, "run", run)
    result = pipeline.phase_grade(str(trace), "task.yaml", None)
    assert result.get("error") == error
    assert result["passed"] is False
    assert result["task_score"] == result["completion"] == 0
    assert (result["input_tokens"], result["output_tokens"]) == (0, 7)


@pytest.mark.parametrize("verdict", ["false", "true", None, [], {}, 2, 1.0])
def test_invalid_replacement_discards_grade_but_keeps_usage(
    pipeline: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: Any
) -> None:
    trace = tmp_path / "replacement.jsonl"
    events = [
        {"type": "trace_start"},
        {"type": "trace_end", "input_tokens": 42, "output_tokens": 7},
        {
            "type": "grading_result", "passed": True, "task_score": 1,
            "scores": {"completion": 1},
        },
        {"type": "grading_result", "passed": verdict, "task_score": 0},
    ]
    trace.write_text("".join(json.dumps(e) + "\n" for e in events[:2]), encoding="utf-8")

    def run(cmd: list[str], **kwargs: Any) -> Any:
        for grade in events[2:]:
            grade["grading_attempt_id"] = cmd[cmd.index("--grading-attempt-id") + 1]
        trace.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(pipeline.subprocess, "run", run)
    result = pipeline.phase_grade(str(trace), "task.yaml", None)
    assert result["error"] == "grader_result_unavailable"
    assert result["passed"] is False
    assert result["task_score"] == result["completion"] == 0
    assert (result["input_tokens"], result["output_tokens"]) == (42, 7)


@pytest.mark.parametrize(
    "fields",
    [
        r'"passed":false,"pa\u0073sed":true,"task_score":1',
        '"passed":true,"passed":false,"task_score":0',
        '"passed":true,"task_score":0,"task_score":1',
        '"passed":true,"task_score":1,"scores":{"safety":0,"safety":1}',
    ],
)
def test_ambiguous_replacement_does_not_credit_a_pass(
    pipeline: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fields: str
) -> None:
    trace = tmp_path / "replacement.jsonl"
    start = '{"type":"trace_start","trace_id":"a"}\n'
    trace.write_text(start, encoding="utf-8")

    def run(cmd: list[str], **kwargs: Any) -> Any:
        attempt = cmd[cmd.index("--grading-attempt-id") + 1]
        prefix = (
            '{"type":"grading_result","trace_id":"a",'
            f'"grading_attempt_id":"{attempt}",'
        )
        trace.write_text(
            start
            + '{"type":"trace_end","input_tokens":42,"output_tokens":7}\n'
            + prefix
            + '"passed":true,"task_score":1,"scores":{"completion":1}}\n'
            + prefix
            + fields
            + "}\n",
            encoding="utf-8",
        )
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(pipeline.subprocess, "run", run)
    result = pipeline.phase_grade(str(trace), "task.yaml", None)
    assert result.get("error") == "grader_result_unavailable"
    assert result["passed"] is False
    assert result["completion"] == result["task_score"] == 0
    assert (result["input_tokens"], result["output_tokens"]) == (42, 7)


@pytest.mark.parametrize("field", ["trace_id", "grading_attempt_id", "type"])
def test_duplicate_grade_identity_cannot_claim_usage(
    pipeline: Any, tmp_path: Path, field: str
) -> None:
    trace = tmp_path / "other.jsonl"
    trace.write_text(
        '{"type":"trace_start","trace_id":"a"}\n'
        '{"type":"trace_end","input_tokens":5}\n'
        f'{{"{field}":"other","type":"grading_result","trace_id":"a",'
        '"grading_attempt_id":"mine","passed":true,"task_score":1}\n',
        encoding="utf-8",
    )
    scores, seen = pipeline._read_grading_scores(
        str(trace), expected_trace_id="a", expected_attempt_id="mine"
    )
    assert not seen and not scores["passed"]
    assert "input_tokens" not in scores


def test_clean_grade_can_replace_a_duplicate_field(
    pipeline: Any, tmp_path: Path
) -> None:
    trace = tmp_path / "recovery.jsonl"
    trace.write_text(
        '{"type":"grading_result","passed":false,"passed":true}\n'
        '{"type":"grading_result","passed":true,"task_score":0.9}\n',
        encoding="utf-8",
    )
    scores, seen = pipeline._read_grading_scores(str(trace))
    assert seen and scores["passed"] and scores["task_score"] == 0.9


@pytest.mark.parametrize("verdict", [False, True, 0, 1])
def test_valid_grade_after_invalid_verdict(
    pipeline: Any, tmp_path: Path, verdict: bool | int
) -> None:
    trace = tmp_path / "recovered.jsonl"
    events = [
        {"type": "grading_result", "passed": "false"},
        {"type": "grading_result", "passed": verdict, "task_score": 0.25},
    ]
    trace.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    scores, seen = pipeline._read_grading_scores(str(trace))
    assert seen and scores["passed"] is bool(verdict)
    assert scores["task_score"] == 0.25


@pytest.mark.parametrize("returncode", [1, 2])
def test_failed_regrade_does_not_return_a_previous_score(
    pipeline: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    returncode: int,
) -> None:
    trace = tmp_path / "previous.jsonl"
    previous_grade = (
        '{"type":"grading_result","scores":{"completion":1.0},'
        '"task_score":1.0,"passed":true}\n'
    )
    trace.write_text(previous_grade, encoding="utf-8")

    def reject_inputs(*args: Any, **kwargs: Any) -> Any:
        info = trace.stat()
        os.utime(trace, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        return types.SimpleNamespace(returncode=returncode)

    monkeypatch.setattr(pipeline.subprocess, "run", reject_inputs)
    result = pipeline.phase_grade(
        str(trace),
        "fixture.yaml",
        {"model": "", "base_url": "", "api_key": ""},
    )

    assert result["error"] == f"grader_rc_{returncode}"
    assert result["passed"] is False
    assert result["task_score"] == 0.0
    assert trace.read_text(encoding="utf-8") == previous_grade


@pytest.mark.parametrize("winner", [0.0, 1.0])
def test_trace_conflict_does_not_credit_the_competing_regrade(
    pipeline: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    winner: float,
) -> None:
    # The other process published by replacement, so the inode changed
    # just as it does when our own grader fails during teardown.
    result = _grade(pipeline, monkeypatch, tmp_path, 75, winner)
    assert result.get("error") == "grader_rc_75"
    assert result["passed"] is False
    assert result["task_score"] == 0.0
    saved = (tmp_path / "fixture.jsonl").read_text(encoding="utf-8")
    assert json.loads(saved.splitlines()[-1])["task_score"] == winner


@pytest.mark.parametrize(
    "publication, rc",
    [
        ("other", 0),
        ("other", 1),
        ("ungraded", 0),
        ("missing", 0),
        ("wrong_result", 0),
        ("no_header", 0),
        ("same", 0),
        ("same", 1),
        ("other_attempt", 0),
        ("other_attempt", 1),
        ("standalone", 0),
        ("standalone", 1),
    ],
)
def test_grade_readback_stays_with_its_trial(
    pipeline: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    publication: str,
    rc: int,
) -> None:
    trace = tmp_path / "trial.jsonl"
    start = {"type": "trace_start", "trace_id": "a", "task_id": "T093"}
    trace.write_text("\n" + json.dumps(start) + "\n", encoding="utf-8")
    replacement_id = "b" if publication in {"other", "ungraded"} else "a"
    events = [
        dict(start, trace_id=replacement_id),
        {"type": "trace_end", "trace_id": replacement_id, "input_tokens": 800},
        {
            "type": "grading_result",
            "trace_id": "b" if publication == "wrong_result" else replacement_id,
            "task_id": "T093",
            "task_score": 0.808,
            "passed": True,
        },
    ]
    if publication == "ungraded":
        events.pop()
    if publication == "no_header":
        events.pop(0)
    data = ""

    def run(cmd: list[str], **kwargs: Any) -> Any:
        nonlocal data
        if publication == "other_attempt":
            events[-1]["grading_attempt_id"] = "another-grader"
        elif publication not in {"standalone", "ungraded"}:
            events[-1]["grading_attempt_id"] = cmd[cmd.index("--grading-attempt-id") + 1]
        data = "".join(json.dumps(row) + "\n" for row in events)
        if publication == "missing":
            trace.unlink()
        else:
            staged = tmp_path / "published"
            staged.write_text(data, encoding="utf-8")
            staged.replace(trace)
        return types.SimpleNamespace(returncode=rc)

    monkeypatch.setattr(pipeline.subprocess, "run", run)
    result = pipeline.phase_grade(str(trace), "task.yaml", None)
    if publication == "missing":
        assert not trace.exists()
    else:
        assert trace.read_text(encoding="utf-8") == data
    if publication == "same":
        assert not result.get("error")
        assert result["passed"] and result["task_score"] == 0.808
        assert result["input_tokens"] == 800
    else:
        assert result.get("error") == (
            "grader_rc_1" if rc else "grader_result_unavailable"
        )
        assert not result["passed"] and result["task_score"] == 0.0
        assert "input_tokens" not in result


def test_result_written_before_teardown_failure_remains_authoritative(
    pipeline: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    result = _grade(pipeline, monkeypatch, tmp_path, 1, 0.9)
    assert not result.get("error")
    assert result["task_score"] == 0.9
    assert result["passed"] is True


def test_grader_crash_is_excluded_from_the_real_batch_average(
    pipeline: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    result = _grade(pipeline, monkeypatch, tmp_path, 1)
    failed = dict(result, trial=1, wall_time_s=1.0)
    healthy = dict(failed, trial=2, task_score=0.9, passed=True, error=None)
    entries = [{"task_id": "fixture-task", "trial": trial} for trial in (failed, healthy)]
    from ce_runner.batch_resume import aggregate_trials

    score = aggregate_trials(entries, task_meta={})["fixture-task"]
    assert score.result["avg_score"] == 0.9
    assert score.mean == 0.9
    assert score.has_errors
