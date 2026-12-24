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

import ast
import importlib.util
import json
import math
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
    trace.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    monkeypatch.setattr(
        pipeline.subprocess, "run", lambda *a, **kw: types.SimpleNamespace(returncode=0)
    )
    result = pipeline.phase_grade(str(trace), "task.yaml", None)
    assert result["error"] == "grader_result_unavailable"
    assert result["passed"] is False
    assert result["task_score"] == result["completion"] == 0
    assert (result["input_tokens"], result["output_tokens"]) == (42, 7)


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
    data = "".join(json.dumps(row) + "\n" for row in events)

    def run(*args: Any, **kwargs: Any) -> Any:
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
    source = RUNNER / "batch_runner.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    run = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_run_batch"
    )

    def assigns(node: ast.stmt, name: str) -> bool:
        return isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        )

    begin = next(i for i, node in enumerate(run.body) if assigns(node, "task_results"))
    end = next(i for i, node in enumerate(run.body) if assigns(node, "avg_score_final"))
    estimator = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "pass_at_k"
    )
    context = {"math": math, "batch_results": entries}
    module = ast.Module(body=[estimator, *run.body[begin : end + 1]], type_ignores=[])
    exec(compile(module, str(source), "exec"), context)
    assert context["task_results"]["fixture-task"]["avg_score"] == 0.9
    assert context["avg_score_final"] == 0.9
    assert context["n_errored"] == 1
