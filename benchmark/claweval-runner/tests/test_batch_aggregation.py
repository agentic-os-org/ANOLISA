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

"""Test batch result aggregation and statistics.

Covers:
- pass_at_k calculation
- batch_results.json structure
- batch_summary.json structure
- Multi-trial aggregation
- Error handling

Task type coverage:
- T tasks: single/multi trial
- M tasks: sandbox flag + env_snapshot
- C tasks: user_agent_rounds
"""

import importlib.util
import json
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from ce_runner import batch_resume, batch_runner


def _finish(entries, tmp_path, trials, monkeypatch):
    output = []
    monkeypatch.setattr(batch_runner, "log", output.append)
    monkeypatch.setattr(batch_runner, "detach_log_file", lambda: None)
    options = {"task_meta": {}, "chunk_size": 1, "n_chunks": 1}
    save = partial(
        batch_resume.write_batch_checkpoint,
        tmp_path, entries, trials_per_task=trials, judge_model="fixture-judge", **options,
    )
    batch_runner._finish_batch(
        entries, trace_dir=str(tmp_path), trials=trials, parallel=1, save_checkpoint=save, **options,
    )
    return output


def test_checkpoint_scores_its_private_snapshot_once(tmp_path, monkeypatch):
    entries = [_completed_trial("b", 2), _completed_trial("a", 1), _completed_trial("b", 1)]
    entries[0]["trial"]["detail"] = {"flags": ["ok"]}
    written = {}

    def capture(path, data):
        written[path.name] = data

    monkeypatch.setattr(batch_resume, "atomic_write_json", capture)
    batch_resume.write_batch_checkpoint(
        tmp_path, entries, task_meta={}, trials_per_task=2, chunk_size=1, n_chunks=2,
        pass_at_k_fn=lambda n, c, k: 0.123,
    )
    snapshot = written["batch_checkpoint.json"]["entries"]
    results = written["batch_results.json"]
    assert [row["task_id"] for row in results] == ["b", "a"]
    assert [trial["trial"] for trial in results[0]["trials"]] == [1, 2]
    assert [entry["trial"]["trial"] for entry in snapshot] == [2, 1, 1]
    assert results[0]["pass_at_1"] == 0.123
    entries[0]["trial"]["detail"]["flags"].clear()
    assert snapshot[0]["trial"]["detail"]["flags"] == ["ok"]
    assert results[0]["trials"][1] is snapshot[0]["trial"]


def _completed_trial(task_id: str, number: int) -> dict[str, Any]:
    score = 0.2 if number == 1 else 0.9
    return {
        "task_id": task_id,
        "trial": {
            "trial": number,
            "task_score": score,
            "passed": score >= 0.75,
            "wall_time_s": 1.0,
        },
    }


@pytest.mark.parametrize("completion_order", [[2, 1], [3, 2, 1], [1, 2], [1]])
def test_trial_identity_survives_grading_completion_order(completion_order: list[int]) -> None:
    entries = [_completed_trial("task-a", number) for number in completion_order]
    scores = batch_resume.aggregate_trials(entries, task_meta={})
    task = scores["task-a"].result
    assert [entry["trial"]["trial"] for entry in entries] == completion_order
    assert [trial["trial"] for trial in task["trials"]] == sorted(completion_order)
    assert {trial["trial"]: trial["task_score"] for trial in task["trials"]} == {
        number: (0.2 if number == 1 else 0.9) for number in completion_order
    }
    assert task["avg_score"] == pytest.approx(
        sum(entry["trial"]["task_score"] for entry in entries) / len(entries), abs=0.0001
    )


def test_interleaved_tasks_keep_trial_labels_in_the_real_report(tmp_path, monkeypatch) -> None:
    entries = [
        _completed_trial("task-b", 2),
        _completed_trial("task-a", 2),
        _completed_trial("task-b", 1),
        _completed_trial("task-a", 1),
    ]
    _finish(entries, tmp_path, 2, monkeypatch)
    data = json.loads((tmp_path / "batch_results.json").read_text())
    assert [task["task_id"] for task in data] == ["task-b", "task-a"]
    path = Path(__file__).parents[1] / "scripts" / "summarize_results.py"
    spec = importlib.util.spec_from_file_location("fixture_summary", path)
    assert spec is not None and spec.loader is not None
    summary = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(summary)
    rows = summary.build_table(data)
    label_index = rows[0].index("Trial")
    score_index = rows[0].index("Task Score")
    assert [(row[label_index], row[score_index]) for row in rows[1:]] == [
        ("#1", "0.20"),
        ("#2", "0.90"),
        ("#1", "0.20"),
        ("#2", "0.90"),
    ]
    summary = json.loads((tmp_path / "batch_summary.json").read_text())
    assert summary["pass_at_2"] == 2
    assert summary["pass_hat_2"] == 0
    assert summary["total_wall_time_s"] == len(entries)


class TestPassAtK:
    """Test pass@k estimator."""

    def test_pass_at_k_all_pass(self):
        """All trials pass -> pass@k = 1.0."""
        from ce_runner.batch_runner import pass_at_k

        assert pass_at_k(5, 5, 1) == 1.0

    def test_pass_at_k_none_pass(self):
        """No trials pass -> pass@k = 0.0."""
        from ce_runner.batch_runner import pass_at_k

        assert pass_at_k(5, 0, 1) == 0.0

    def test_pass_at_k_partial(self):
        """Partial pass rate."""
        from ce_runner.batch_runner import pass_at_k

        result = pass_at_k(10, 5, 1)
        assert 0.0 < result < 1.0

    def test_pass_at_k_k_greater_than_n_minus_c(self):
        """k > n-c returns 1.0."""
        from ce_runner.batch_runner import pass_at_k

        # n=5, c=4, k=2 -> n-c=1 < k -> returns 1.0
        assert pass_at_k(5, 4, 2) == 1.0

    def test_pass_at_k_zero_trials_or_zero_passes_returns_zero(self):
        """Zero trials, zero passes (even when k > n), or non-positive k must not return 1.0."""
        from ce_runner.batch_runner import pass_at_k

        assert pass_at_k(0, 0, 1) == 0.0
        assert pass_at_k(2, 0, 3) == 0.0
        assert pass_at_k(3, 2, 0) == 0.0
        assert pass_at_k(-1, 0, 1) == 0.0
        assert pass_at_k(3, -1, 1) == 0.0
        assert pass_at_k(3, 5, 1) == 1.0


@pytest.mark.parametrize(
    "trials, outcomes", [(1, [[True], [False]]), (2, [[True, False], [True, True]])]
)
def test_summary_files_and_console_share_single_draw_metric(tmp_path, trials, outcomes, monkeypatch):
    entries = []
    for task, passes in enumerate(outcomes):
        for trial, passed in enumerate(passes, 1):
            entry = _completed_trial(str(task), trial)
            entry["trial"].update(
                passed=passed,
                task_score=float(passed),
                completion=1,
                communication=1,
                robustness=1,
                safety=1,
            )
            entries.append(entry)
    output = _finish(entries, tmp_path, trials, monkeypatch)
    tasks = json.loads((tmp_path / "batch_results.json").read_text())
    checkpoint = json.loads((tmp_path / "batch_checkpoint.json").read_text())
    assert checkpoint["judge_model"] == "fixture-judge"
    summary = json.loads((tmp_path / "batch_summary.json").read_text())
    expected = sum(task["pass_at_1"] for task in tasks) / len(tasks)
    assert summary["mean_pass_at_1"] == expected
    assert summary[f"pass_at_{trials}"] == sum(any(values) for values in outcomes)
    if trials == 2:
        assert "  pass@1: 75.0%" in output and "  pass@2: 2/2" in output
    else:
        assert output.count("  pass@1: 1/2") == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_batch_average_is_independent_of_task_order(tmp_path, monkeypatch, reverse):
    entries = []
    for i, score in enumerate((0.5, 0.5, 0.501, 0.506)):
        entry = _completed_trial(f"T{i}", 1)
        entry["trial"].update(
            task_score=score, completion=score, communication=score, robustness=score, safety=score,
        )
        entries.append(entry)
    if reverse:
        entries.reverse()

    _finish(entries, tmp_path, 1, monkeypatch)
    summary = json.loads((tmp_path / "batch_summary.json").read_bytes())
    assert summary["avg_score"] == 0.5018
    assert summary["task_mean_sum"] == "fsum"


@pytest.mark.parametrize("last", [(0.7499, 0.7501), (0.7501, 0.7499)])
def test_trial_order_cannot_flip_the_task_verdict(tmp_path, monkeypatch, last):
    entries = []
    for n, score in enumerate((0.7498, 0.75, *last), 1):
        entry = _completed_trial("boundary", n)
        entry["trial"].update(task_score=score, passed=score >= 0.75)
        entries.append(entry)
    batch_resume.write_batch_checkpoint(
        tmp_path, entries, task_meta={}, trials_per_task=4, chunk_size=1, n_chunks=1
    )
    path = tmp_path / "batch_results.json"
    saved = path.read_bytes()
    (task,) = json.loads(saved)
    assert task["avg_score"] == 0.75
    assert task["avg_passed"] is True
    assert task["pass_at_1"] == 0.5

    _finish(entries, tmp_path, 4, monkeypatch)
    assert path.read_bytes() == saved
    summary = json.loads((tmp_path / "batch_summary.json").read_bytes())
    assert summary["avg_score"] == 0.75
    assert summary["trial_score_sum"] == "fsum"


@pytest.mark.parametrize(
    "scores, average, passed",
    [([0.7499, 0.75, 0.75], 0.75, True), ([0.7499], 0.7499, False), ([0.75], 0.75, True)],
)
def test_average_status_matches_reported_score(tmp_path, scores, average, passed, monkeypatch):
    from ce_runner.batch_resume import write_batch_checkpoint

    entries = []
    for number, score in enumerate(scores, 1):
        entry = _completed_trial("boundary", number)
        entry["trial"].update(
            task_score=score, passed=score >= 0.75,
            completion=1, communication=1, robustness=1, safety=1,
        )
        entries.append(entry)

    # Compare the saved chunk with finalization of exactly the same trials.
    write_batch_checkpoint(
        tmp_path, entries, task_meta={"boundary": {}}, trials_per_task=len(scores),
        chunk_size=1, n_chunks=1,
    )
    checkpoint, = json.loads((tmp_path / "batch_results.json").read_text(encoding="utf-8"))

    output = _finish(entries, tmp_path, len(scores), monkeypatch)
    task, = json.loads((tmp_path / "batch_results.json").read_text())
    assert task["avg_score"] == average
    assert task["avg_passed"] is passed
    assert checkpoint == task
    row = next(line for line in output if line.strip().startswith("boundary "))
    assert row.split()[2] == ("PASS" if passed else "FAIL")


def test_summary_uses_unrounded_means_and_counts_partial_errors(tmp_path, monkeypatch):
    entries = []
    for tid, score in (("a", 0.74996), ("b", 0.50016), ("c", 0.50016)):
        valid = _completed_trial(tid, 1)
        valid["trial"].update(
            task_score=score, passed=False, completion=1, communication=1, robustness=1, safety=1
        )
        entries.append(valid)
    for tid in "ad":
        error = _completed_trial(tid, 2)
        error["trial"].update(
            error="timeout", passed=True, completion=0, communication=0, robustness=0, safety=0
        )
        entries.append(error)

    entries[0]["web_real_warned"] = True
    batch_resume.write_batch_checkpoint(
        tmp_path, entries, task_meta={}, trials_per_task=2, chunk_size=1, n_chunks=1,
    )
    path = tmp_path / "batch_results.json"
    incremental = path.read_bytes()
    output = _finish(entries, tmp_path, 2, monkeypatch)
    assert path.read_bytes() == incremental
    tasks = json.loads(incremental)
    assert tasks[0]["task_note"] == [batch_resume.SEARCH_WARNING]
    assert list(tasks[0]) == [
        "task_id", "task_name", "difficulty", "trials", "error",
        "avg_score", "pass_at_1", "pass_hat_k", "avg_passed", "task_note",
    ]
    summary = json.loads((tmp_path / "batch_summary.json").read_text())
    assert [task["avg_score"] for task in tasks] == [0.75, 0.5002, 0.5002, 0.0]
    # Rounding individual means first would give 0.5835.
    assert summary["avg_score"] == 0.5834
    assert summary["errored"] == 2
    assert summary["pass_at_2"] == summary["pass_hat_2"] == 0
    assert summary["total_wall_time_s"] == 5
    assert any(line.split()[:3] == ["a", "0.75", "PASS"] for line in output)
    assert any(line.split()[:3] == ["d", "0.00", "ERROR"] for line in output)
