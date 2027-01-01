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

"""A resumed batch must preserve the model and sandbox behind each grade."""

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ce_runner import batch_runner, pipeline, run_task, sandbox, sandbox_helpers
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

    def dialogue(session_id, yaml, timeout, config, *, agent_id, progress):
        assert config["model_id"]
        return batch_runner.run_agent(session_id, yaml, timeout, agent_id=agent_id)

    monkeypatch.setattr(batch_runner, "run_agent_with_user_agent", dialogue)

    def run(
        model: str,
        *,
        resume: bool = False,
        retry: bool = False,
        key: str = "test-key",
        simulator: str = "",
        trials: int = 1,
        agent_model: str = "agent",
        image: str | None = None,
    ) -> None:
        args = _make_batch_args(
            tasks,
            trials=trials,
            resume_from=str(traces) if resume else None,
            retry_failed=retry,
        )
        args.sandbox_image = image
        batch_runner.run_batch(
            args,
            get_judge_config=lambda _: {
                "model": model,
                "api_key": key,
                "base_url": "offline-judge",
            },
            get_model_config=lambda _: {
                "model_id": agent_model,
                "api_key": "k",
                "base_url": "offline",
            },
            get_user_agent_config=lambda _: run_task.get_user_agent_config(
                {
                    "judge": {"api_key": key, "model_id": model},
                    "user_agent_model": {
                        "model_id": simulator,
                        "base_url": "offline-user",
                    },
                }
            ),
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


def _dialogue_task(tasks: Path) -> None:
    task = _make_task_dir(tasks, "C001", "C001") / "task.yaml"
    with task.open("a", encoding="utf-8") as stream:
        stream.write("user_agent:\n  enabled: true\n")


@pytest.mark.parametrize("judge", ["judge-a", "judge-b"])
def test_resume_keeps_the_simulator_for_retained_grades(
    batch: Batch, judge: str
) -> None:
    tasks, traces, work, gateway, scores, run = batch
    _dialogue_task(tasks)
    scores["C001", 2] = {"error": "timeout", "task_score": 0, "passed": False}
    run(judge, simulator="sim-a", trials=2)
    before = {f: f.read_bytes() for f in traces.glob("*.json")}
    work.clear()
    gateway.clear()
    scores.clear()

    with pytest.raises(SystemExit) as error:
        run(judge, simulator="sim-b", trials=2, resume=True, retry=True)
    assert error.value.code == 1
    assert not gateway and not work
    assert before == {f: f.read_bytes() for f in traces.glob("*.json")}

    run(judge, simulator=" sim-a ", trials=2, resume=True, retry=True, key="rotated")
    assert work == [("C001", 2)]
    raw = (traces / "batch_checkpoint.json").read_text(encoding="utf-8")
    for row in json.loads(raw)["entries"]:
        if row["task_id"] == "C001":
            assert row["user_agent_model"] == "sim-a"
        else:
            assert "user_agent_model" not in row
    assert "rotated" not in raw and "offline-user" not in raw


def test_only_retained_dialogue_scores_bind_the_simulator(batch: Batch) -> None:
    tasks, traces, work, _, scores, run = batch
    _dialogue_task(tasks)
    scores["C001", 1] = {"error": "timeout", "task_score": 0, "passed": False}
    run("judge-a", simulator="sim-a")
    scores.clear()
    work.clear()
    # T001 is retained. C001 has no grade, so it can use the judge fallback.
    run("judge-a", simulator=" ", resume=True, retry=True)
    assert work == [("C001", 1)]
    run("judge-a", simulator="judge-a", resume=True)
    with pytest.raises(SystemExit):
        run("judge-a", simulator="sim-b", resume=True)
    checkpoint = traces / "batch_checkpoint.json"
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    row = next(r for r in saved["entries"] if r["task_id"] == "C001")
    assert row.pop("user_agent_model") == "judge-a"
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")
    run("judge-a", simulator="sim-b", resume=True)
    assert work == [("C001", 1)]


@pytest.mark.parametrize("invalid", [None, 7, " "])
def test_invalid_saved_simulator_preserves_the_checkpoint(
    batch: Batch, invalid: Any
) -> None:
    tasks, traces, work, gateway, _, run = batch
    _dialogue_task(tasks)
    run("judge-a", simulator="sim-a")
    path = traces / "batch_checkpoint.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    row = next(r for r in saved["entries"] if r["task_id"] == "C001")
    row["user_agent_model"] = invalid
    path.write_text(json.dumps(saved), encoding="utf-8")
    before = path.read_bytes()
    work.clear()
    gateway.clear()
    with pytest.raises(SystemExit):
        run("judge-a", simulator="sim-a", resume=True)
    assert not work and not gateway and path.read_bytes() == before


@pytest.mark.parametrize("legacy_results", [False, True])
def test_rewrite_preserves_unknown_simulator_per_trial(
    batch: Batch, legacy_results: bool
) -> None:
    tasks, traces, work, gateway, scores, run = batch
    _dialogue_task(tasks)
    scores["C001", 2] = {"error": "timeout", "task_score": 0, "passed": False}
    run("judge-a", simulator="sim-a", trials=2)
    path = traces / "batch_checkpoint.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    if legacy_results:
        path.unlink()
    else:
        for row in saved["entries"]:
            row.pop("user_agent_model", None)
        path.write_text(json.dumps(saved), encoding="utf-8")
    scores.clear()
    work.clear()
    run("judge-a", simulator="sim-b", trials=2, resume=True, retry=True)
    assert work == [("C001", 2)]

    rewritten = json.loads(path.read_text(encoding="utf-8"))
    rows = {
        row["trial"]["trial"]: row
        for row in rewritten["entries"]
        if row["task_id"] == "C001"
    }
    assert "user_agent_model" not in rows[1]
    assert rows[2]["user_agent_model"] == "sim-b"
    run("judge-a", simulator="sim-b", trials=2, resume=True)
    assert json.loads(path.read_bytes())["entries"] == rewritten["entries"]
    gateway.clear()
    with pytest.raises(SystemExit):
        run("judge-a", simulator="sim-c", trials=2, resume=True)
    assert not gateway and work == [("C001", 2)]


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("extend", [False, True])
def test_changed_agent_model_stops_before_reusing_scores(
    batch: Batch, retry: bool, extend: bool
) -> None:
    tasks, traces, work, gateway, _, run = batch
    run("judge-a", agent_model="model-a")
    assert outcomes(traces) == {"T001": 1.0}
    if extend:
        _make_task_dir(tasks, "T002", "T002")
    before = {f: f.read_bytes() for f in traces.glob("*.json")}
    work.clear()
    gateway.clear()
    try:
        run("judge-a", agent_model="model-b", resume=True, retry=retry)
    except SystemExit as error:
        assert error.code == 1
    else:
        pytest.fail(
            f"Retained a verdict from model-a under model-b: {outcomes(traces)}"
        )
    assert not gateway and not work
    assert before == {f: f.read_bytes() for f in traces.glob("*.json")}


def test_same_agent_model_after_key_rotation_only_runs_new_tasks(batch: Batch) -> None:
    tasks, traces, work, _, _, run = batch
    run("judge-a", agent_model="model-a")
    _make_task_dir(tasks, "T002", "T002")
    run("judge-a", agent_model="model-a", resume=True, key="rotated-test-key")
    assert work == [("T001", 1), ("T002", 1)]
    assert outcomes(traces) == {"T001": 1.0, "T002": 1.0}
    checkpoint = (traces / "batch_checkpoint.json").read_text(encoding="utf-8")
    saved = json.loads(checkpoint)
    assert {row["model_id"] for row in saved["entries"]} == {"model-a"}
    assert "test-key" not in checkpoint and "rotated-test-key" not in checkpoint


def test_retry_without_retained_scores_can_switch_agent_models(batch: Batch) -> None:
    _, traces, work, _, scores, run = batch
    scores["T001", 1] = {"error": "timeout", "passed": False, "task_score": 0}
    run("judge-a", agent_model="model-a")
    scores.clear()
    run("judge-a", agent_model="model-b", resume=True, retry=True)
    assert work == [("T001", 1), ("T001", 1)]
    assert outcomes(traces) == {"T001": 1.0}
    saved = json.loads(
        (traces / "batch_checkpoint.json").read_text(encoding="utf-8")
    )
    assert {row.get("model_id") for row in saved["entries"]} == {"model-b"}


def test_retained_failing_grade_blocks_agent_model_change(batch: Batch) -> None:
    _, traces, work, gateway, scores, run = batch
    scores["T001", 1] = {"task_score": 0.2, "passed": False}
    run("judge-a", agent_model="model-a")
    before = {f: f.read_bytes() for f in traces.glob("*.json")}
    work.clear()
    gateway.clear()
    with pytest.raises(SystemExit) as error:
        run("judge-a", agent_model="model-b", resume=True)
    assert error.value.code == 1
    assert not gateway and not work
    assert before == {f: f.read_bytes() for f in traces.glob("*.json")}


@pytest.mark.parametrize("legacy_results", [False, True])
def test_rewrite_preserves_unknown_model_per_trial(
    batch: Batch, legacy_results: bool
) -> None:
    _, traces, work, gateway, scores, run = batch
    scores["T001", 2] = {"error": "timeout", "passed": False, "task_score": 0}
    run("judge-a", agent_model="model-a", trials=2)
    path = traces / "batch_checkpoint.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    if legacy_results:
        path.unlink()
    else:
        for row in saved["entries"]:
            row.pop("model_id", None)
        path.write_text(json.dumps(saved), encoding="utf-8")
    scores.clear()
    work.clear()
    run("judge-a", agent_model="model-b", trials=2, resume=True, retry=True)
    assert work == [("T001", 2)]

    rewritten = json.loads(path.read_text(encoding="utf-8"))
    rows = {
        row["trial"]["trial"]: row
        for row in rewritten["entries"]
        if row["task_id"] == "T001"
    }
    assert "model_id" not in rows[1]
    assert rows[2]["model_id"] == "model-b"
    run("judge-a", agent_model="model-b", trials=2, resume=True)
    assert json.loads(path.read_bytes())["entries"] == rewritten["entries"]
    gateway.clear()
    with pytest.raises(SystemExit):
        run("judge-a", agent_model="model-c", trials=2, resume=True)
    assert not gateway and work == [("T001", 2)]


@pytest.mark.parametrize("invalid", [None, 7, " "])
def test_invalid_saved_model_id_preserves_the_checkpoint(
    batch: Batch, invalid: Any
) -> None:
    _, traces, work, gateway, _, run = batch
    run("judge-a", agent_model="model-a")
    path = traces / "batch_checkpoint.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["entries"][0]["model_id"] = invalid
    path.write_text(json.dumps(saved), encoding="utf-8")
    before = path.read_bytes()
    work.clear()
    gateway.clear()
    with pytest.raises(SystemExit) as error:
        run("judge-a", agent_model="model-a", resume=True)
    assert error.value.code == 1
    assert not gateway and not work
    assert path.read_bytes() == before


@pytest.mark.parametrize("retry", [False, True])
def test_retained_grade_requires_the_original_image(
    batch: Batch, retry: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    _, traces, work, gateway, scores, run = batch
    scores["T001", 2] = {"error": "timeout", "passed": False, "task_score": 0}
    run("judge-b", image="team/worker:v1", trials=2)
    before = {f: f.read_bytes() for f in traces.glob("*.json")}
    work.clear()
    gateway.clear()
    scores.clear()

    # Judge B failed trial 1. That grade survives even with --retry-failed.
    with pytest.raises(SystemExit) as error:
        run("judge-b", trials=2, resume=True, retry=retry)
    assert error.value.code == 1
    assert "Sandbox image mismatch for T001 trial 1" in capsys.readouterr().out
    assert not gateway and not work
    assert before == {f: f.read_bytes() for f in traces.glob("*.json")}

    run("judge-b", image="team/worker:v1", trials=2, resume=True, retry=True)
    assert work == [("T001", 2)]


def test_worker_image_must_match_the_batch(
    batch: Batch, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, traces, work, _, _, run = batch
    setup = batch_runner.setup_parallel_workers

    def changed_slot(*args: Any, **kwargs: Any) -> dict:
        result = setup(*args, **kwargs)
        for slot in result["task_slots"].values():
            slot["sandbox_image"] = "team/worker:wrong"
        return result

    monkeypatch.setattr(batch_runner, "setup_parallel_workers", changed_slot)
    run("judge-a", image="team/worker:v1")
    checkpoint = json.loads((traces / "batch_checkpoint.json").read_bytes())
    (row,) = checkpoint["entries"]
    assert "Worker sandbox image differs" in row["trial"]["error"]
    assert not work and "sandbox_image" not in row


def test_retry_only_errors_can_switch_to_the_default_image(batch: Batch) -> None:
    _, traces, work, _, scores, run = batch
    scores["T001", 1] = {"error": "timeout", "passed": False, "task_score": 0}
    run("judge-a", image="team/worker:v1")
    path = traces / "batch_checkpoint.json"
    assert "sandbox_image" not in json.loads(path.read_bytes())["entries"][0]
    scores.clear()
    run("judge-a", resume=True, retry=True)
    default = sandbox_helpers.DEFAULT_SANDBOX_IMAGE
    assert json.loads(path.read_bytes())["entries"][0]["sandbox_image"] == default
    run("judge-a", image=default, resume=True)
    assert work == [("T001", 1), ("T001", 1)]


@pytest.mark.parametrize("results_only", [False, True])
def test_legacy_image_stays_unknown_after_retry(
    batch: Batch, results_only: bool
) -> None:
    _, traces, _, _, scores, run = batch
    scores["T001", 2] = {"error": "timeout", "passed": False, "task_score": 0}
    run("judge-a", trials=2)
    path = traces / "batch_checkpoint.json"
    if results_only:
        path.unlink()
    else:
        saved = json.loads(path.read_bytes())
        for row in saved["entries"]:
            row.pop("sandbox_image", None)
        path.write_text(json.dumps(saved), encoding="utf-8")
    scores.clear()
    run("judge-a", image="team/worker:v2", trials=2, resume=True, retry=True)
    first, second = json.loads(path.read_bytes())["entries"]
    assert "sandbox_image" not in first
    assert second["sandbox_image"] == "team/worker:v2"
    with pytest.raises(SystemExit):
        run("judge-a", trials=2, resume=True)


def test_queued_grade_keeps_the_selected_digest(
    batch: Batch, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks, traces, _, _, _, run = batch
    grader = tasks / "T001" / "grader.py"
    grader.write_bytes(b"original")
    commands = []

    def convert(*args: Any, **kwargs: Any) -> bool:
        grader.write_bytes(b"replacement")
        return True

    def launch(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        commands.append(cmd)
        return SimpleNamespace(returncode=75)

    monkeypatch.setattr(batch_runner, "convert_and_grade_sandbox", sandbox.convert_and_grade_sandbox)
    monkeypatch.setattr(pipeline, "phase_convert", convert)
    monkeypatch.setattr(pipeline, "archive_session_alongside_trace", lambda *args: "")
    monkeypatch.setattr(pipeline, "subprocess", SimpleNamespace(run=launch, DEVNULL=-3))
    run("judge-a")
    (command,) = commands
    expected = command[command.index("--expected-grader-sha256") + 1]
    assert expected == hashlib.sha256(b"original").hexdigest()
    results = json.loads((traces / "batch_results.json").read_text(encoding="utf-8"))
    trial = results[0]["trials"][0]
    assert trial["error"] == "grader_rc_75"
    assert not trial["passed"]


@pytest.mark.parametrize("results_only", [False, True])
@pytest.mark.parametrize("retry", [False, True])
def test_legacy_judge_is_not_inferred_on_rewrite(
    batch: Batch, results_only: bool, retry: bool
) -> None:
    _, traces, work, gateway, scores, run = batch
    scores["T001", 2] = {"error": "timeout", "passed": False, "task_score": 0}
    run("judge-a", trials=2)
    path = traces / "batch_checkpoint.json"
    if results_only:
        path.unlink()
    else:
        saved = json.loads(path.read_bytes())
        saved.pop("judge_model")
        path.write_text(json.dumps(saved), encoding="utf-8")

    scores.clear()
    work.clear()
    run("judge-b", trials=2, resume=True, retry=retry)
    assert work == ([("T001", 2)] if retry else [])
    saved = json.loads(path.read_bytes())
    assert "judge_model" not in saved
    rows = {row["trial"]["trial"]: row for row in saved["entries"]}
    assert "judge_model" not in rows[1]
    if retry:
        assert rows[2]["judge_model"] == "judge-b"
        assert not rows[2]["trial"]["passed"]
    run("judge-b", trials=2, resume=True)
    assert json.loads(path.read_bytes())["entries"] == saved["entries"]

    work.clear()
    gateway.clear()
    if retry:
        before = path.read_bytes()
        with pytest.raises(SystemExit):
            run("judge-c", trials=2, resume=True)
        assert before == path.read_bytes()
        assert not gateway
    else:
        run("judge-a", trials=2, resume=True)
    assert not work


@pytest.mark.parametrize("value", [None, " ", 3, "judge-b"])
def test_invalid_trial_judge_does_not_replace_checkpoint(
    batch: Batch, value: Any
) -> None:
    _, traces, work, gateway, _, run = batch
    run("judge-a")
    path = traces / "batch_checkpoint.json"
    saved = json.loads(path.read_bytes())
    saved["entries"][0]["judge_model"] = value
    path.write_text(json.dumps(saved), encoding="utf-8")
    before = path.read_bytes()
    work.clear()
    gateway.clear()
    with pytest.raises(SystemExit):
        run("judge-a", resume=True)
    assert not work and not gateway and path.read_bytes() == before
