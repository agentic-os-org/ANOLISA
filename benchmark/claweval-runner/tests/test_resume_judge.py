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

"""A resumed batch must not merge scores produced by different judges."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ce_runner import batch_runner, run_task
from tests.test_batch_resume import _make_batch_args, _make_task_dir, _patch_batch_env

Batch = tuple[Path, Path, list, list, dict, Callable[..., None]]


@pytest.fixture
def batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Batch:
    tasks, traces = tmp_path / "tasks", tmp_path / "traces"
    _make_task_dir(tasks, "T001", "T001")
    traces.mkdir()
    work, gateway, scores = [], [], {}
    _patch_batch_env(
        monkeypatch,
        executed_calls=work,
        setup_chunks=[],
        gateway_calls=gateway,
        score_by_call=scores,
    )
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(traces))
    monkeypatch.setattr(
        "ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "sessions")
    )
    grade = batch_runner.convert_and_grade_sandbox

    def judge(
        task: str,
        session: str,
        yaml: str,
        directory: str,
        config: dict,
        *args: Any,
        **kw: Any,
    ) -> dict:
        result = grade(task, session, yaml, directory, config, *args, **kw)
        if not result["error"]:
            passed = config["model"] == "judge-a"
            result.update(passed=passed, task_score=float(passed))
        return result

    monkeypatch.setattr(batch_runner, "convert_and_grade_sandbox", judge)

    def run(
        model: str, *, resume: bool = False, retry: bool = False, key: str = "test-key"
    ) -> None:
        args = _make_batch_args(
            tasks, resume_from=str(traces) if resume else None, retry_failed=retry
        )
        batch_runner.run_batch(
            args,
            get_judge_config=lambda _: {
                "model": model,
                "api_key": key,
                "base_url": "offline-judge",
            },
            get_model_config=lambda _: {
                "model_id": "agent",
                "api_key": "k",
                "base_url": "offline",
            },
            get_user_agent_config=lambda _: {},
            discover_tasks=run_task.discover_tasks,
        )

    return tasks, traces, work, gateway, scores, run


def outcomes(traces: Path) -> dict[str, float]:
    results = json.loads((traces / "batch_results.json").read_text(encoding="utf-8"))
    return {row["task_id"]: row["avg_score"] for row in results}


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("extend", [False, True])
def test_changed_judge_stops_before_reusing_scores(
    batch: Batch, retry: bool, extend: bool
) -> None:
    tasks, traces, work, gateway, _, run = batch
    run("judge-a")
    assert outcomes(traces) == {"T001": 1.0}
    if extend:
        _make_task_dir(tasks, "T002", "T002")
    before = {f: f.read_bytes() for f in traces.glob("*.json")}
    work.clear()
    gateway.clear()
    try:
        run("judge-b", resume=True, retry=retry)
    except SystemExit as error:
        assert error.code == 1
    else:
        pytest.fail(
            f"Retained a verdict from judge-a under judge-b: {outcomes(traces)}"
        )
    assert not gateway and not work
    assert before == {f: f.read_bytes() for f in traces.glob("*.json")}


@pytest.mark.parametrize(
    ("model", "credit"), [("judge-b", 1), ("judge-a", 0), ("judge-b", 0)]
)
def test_retry_requires_both_judge_and_grader_to_match(
    batch: Batch, model: str, credit: int
) -> None:
    tasks, traces, work, gateway, scores, run = batch
    grader = tasks / "T001" / "grader.py"
    grader.write_text("credit = 1\n", encoding="utf-8")
    _make_task_dir(tasks, "T002", "T002")
    scores["T002", 1] = {"error": "timeout", "passed": False, "task_score": 0}
    run("judge-a")
    before = {f: f.read_bytes() for f in traces.glob("*.json")}
    scores.clear()
    work.clear()
    gateway.clear()

    grader.write_text(f"credit = {credit}\n", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        run(model, resume=True, retry=True)
    assert error.value.code == 1
    assert not gateway and not work
    assert before == {f: f.read_bytes() for f in traces.glob("*.json")}

    grader.write_text("credit = 1\n", encoding="utf-8")
    run("judge-a", resume=True, retry=True)
    assert work == [("T002", 1)]
    assert outcomes(traces) == {"T001": 1.0, "T002": 1.0}


def test_same_judge_after_key_rotation_only_grades_new_tasks(batch: Batch) -> None:
    tasks, traces, work, _, _, run = batch
    run("judge-a")
    _make_task_dir(tasks, "T002", "T002")
    run(" judge-a ", resume=True, key="rotated-test-key")
    assert work == [("T001", 1), ("T002", 1)]
    assert outcomes(traces) == {"T001": 1.0, "T002": 1.0}
    checkpoint = (traces / "batch_checkpoint.json").read_text(encoding="utf-8")
    assert json.loads(checkpoint)["judge_model"] == "judge-a"
    assert "test-key" not in checkpoint and "offline-judge" not in checkpoint


@pytest.mark.parametrize("invalid", [None, " ", ["judge-a"]])
def test_invalid_saved_identity_cannot_bypass_the_check(
    batch: Batch, invalid: Any
) -> None:
    _, traces, work, _, _, run = batch
    run("judge-a")
    path = traces / "batch_checkpoint.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["judge_model"] = invalid
    path.write_text(json.dumps(saved), encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(SystemExit) as error:
        run("judge-b", resume=True)
    assert error.value.code == 1
    assert path.read_bytes() == before
    assert work == [("T001", 1)]


def test_retry_without_retained_scores_can_switch_judges(batch: Batch) -> None:
    _, traces, work, _, scores, run = batch
    scores["T001", 1] = {"error": "judge timeout", "passed": False, "task_score": 0}
    run("judge-a")
    scores.clear()
    run("judge-b", resume=True, retry=True)
    assert work == [("T001", 1), ("T001", 1)]
    assert outcomes(traces) == {"T001": 0.0}
    # A real failing grade is still evidence and must not be relabelled.
    with pytest.raises(SystemExit):
        run("judge-a", resume=True, retry=True)


def test_old_checkpoint_keeps_its_existing_resume_path(batch: Batch) -> None:
    _, traces, work, _, _, run = batch
    run("judge-a")
    checkpoint = traces / "batch_checkpoint.json"
    original = json.loads(checkpoint.read_text(encoding="utf-8"))
    original.pop("judge_model", None)
    checkpoint.write_text(json.dumps(original), encoding="utf-8")
    run("judge-a", resume=True)
    assert work == [("T001", 1)]
    assert outcomes(traces) == {"T001": 1.0}
