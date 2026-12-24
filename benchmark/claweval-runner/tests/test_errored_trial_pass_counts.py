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

"""Regression tests ensuring errored trials are never credited as passes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from ce_runner import batch_resume


def _checkpoint_results(tmp_path, entries):
    batch_resume.write_batch_checkpoint(
        tmp_path,
        entries,
        task_meta={"T001": {"task_name": "Task 1", "difficulty": "easy"}},
        trials_per_task=len(entries),
        chunk_size=1,
        n_chunks=1,
    )
    return json.loads((tmp_path / "batch_results.json").read_text(encoding="utf-8"))


def _errored_passed_trial(trial_num: int = 1, error: str = "timeout") -> dict[str, Any]:
    return {
        "trial": trial_num,
        "task_score": 1.0,
        "passed": True,
        "wall_time_s": 1.0,
        "error": error,
    }


def _valid_passed_trial(trial_num: int = 1, score: float = 0.9) -> dict[str, Any]:
    return {
        "trial": trial_num,
        "task_score": score,
        "passed": True,
        "wall_time_s": 1.0,
        "error": None,
    }


def test_incremental_results_exclude_errored_trial_from_pass_counts(
    tmp_path: Path,
) -> None:
    payload = [{"task_id": "T001", "trials": [_errored_passed_trial()]}]
    (tmp_path / "batch_results.json").write_text(json.dumps(payload), encoding="utf-8")

    retained, pending = batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)
    assert pending == {"T001": []}

    results = _checkpoint_results(tmp_path, retained)
    assert len(results) == 1
    row = results[0]
    assert len(row["trials"]) == 1
    assert row["error"] == "timeout"
    assert row["avg_score"] == 0.0
    assert row["avg_passed"] is False
    assert row["pass_at_1"] == 0.0
    assert row["pass_hat_k"] == 0.0


def test_resume_retry_failed_still_reschedules_errored_passed_trial(
    tmp_path: Path,
) -> None:
    payload = [{"task_id": "T001", "trials": [_errored_passed_trial()]}]
    (tmp_path / "batch_results.json").write_text(json.dumps(payload), encoding="utf-8")

    retained, pending = batch_resume.load_resume_state(
        tmp_path, ["T001"], trials=1, retry_failed=True
    )
    assert retained == []
    assert pending == {"T001": [1]}


def test_incremental_results_keep_attempted_denominator_for_mixed_trials(tmp_path: Path) -> None:
    entries = [
        {"task_id": "T001", "trial": _valid_passed_trial(1, score=0.9)},
        {"task_id": "T001", "trial": _errored_passed_trial(2)},
    ]
    results = _checkpoint_results(tmp_path, entries)
    row = results[0]
    assert len(row["trials"]) == 2
    assert row["error"] is None
    assert row["avg_score"] == pytest.approx(0.9)
    assert row["avg_passed"] is True
    assert row["pass_at_1"] == pytest.approx(0.5)
    assert row["pass_hat_k"] == pytest.approx(0.25)


def test_final_aggregation_excludes_errored_trial_from_pass_counts() -> None:
    scores = batch_resume.aggregate_trials(
        [{"task_id": "T001", "trial": _errored_passed_trial()}],
        task_meta={},
    )
    score = scores["T001"]
    task = score.result
    assert len(task["trials"]) == 1
    assert score.passes == 0
    assert task["error"] == "timeout"
    assert task["avg_score"] == 0.0
    assert task["avg_passed"] is False
    assert task["pass_at_1"] == 0.0
    assert task["pass_hat_k"] == 0.0
    assert score.has_errors
    assert score.mean is None


def test_final_aggregation_keeps_attempted_denominator_for_mixed_trials() -> None:
    scores = batch_resume.aggregate_trials(
        [
            {"task_id": "T001", "trial": _valid_passed_trial(1, score=0.9)},
            {"task_id": "T001", "trial": _errored_passed_trial(2)},
        ],
        task_meta={},
    )
    score = scores["T001"]
    task = score.result
    assert len(task["trials"]) == 2
    assert score.passes == 1
    assert task["error"] is None
    assert task["avg_score"] == pytest.approx(0.9)
    assert task["avg_passed"] is True
    assert task["pass_at_1"] == pytest.approx(0.5)
    assert task["pass_hat_k"] == pytest.approx(0.25)
    assert score.has_errors
    assert score.mean == pytest.approx(0.9)
