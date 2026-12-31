from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ce_runner import batch_resume, batch_runner


def _trial_entry(
    task_id: str = "T001",
    trial_num: int = 1,
    *,
    score: float = 0.85,
    passed: bool = True,
    error: str | None = None,
    wall_time_s: float = 1.5,
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "trial": {
            "trial": trial_num,
            "task_score": score,
            "passed": passed,
            "completion": 0.8,
            "robustness": 0.8,
            "communication": 0.8,
            "safety": 1.0,
            "error": error,
            "wall_time_s": wall_time_s,
            "session_id": f"sid-{task_id}-t{trial_num}",
            "trace_file": None,
            "session_archive_file": None,
            "session_origin_file": "",
        },
    }


def _write_checkpoint(
    directory: Path, entries: list[dict[str, Any]], *, trials: int = 1
) -> None:
    payload = {
        "schema_version": batch_resume.CHECKPOINT_SCHEMA_VERSION,
        "trials_per_task": trials,
        "entries": entries,
    }
    (directory / batch_resume.CHECKPOINT_FILENAME).write_text(
        json.dumps(payload), encoding="utf-8"
    )


def _write_legacy(directory: Path, entry: dict[str, Any]) -> None:
    results = [{"task_id": entry["task_id"], "trials": [entry["trial"]]}]
    (directory / "batch_results.json").write_text(json.dumps(results), encoding="utf-8")


@pytest.mark.parametrize("legacy", [False, True], ids=["checkpoint", "legacy"])
@pytest.mark.parametrize("score", [2.0, -0.01, 1.0001, 1e308, -1e308])
def test_load_resume_state_rejects_out_of_range_task_score(
    tmp_path: Path, legacy: bool, score: float
) -> None:
    entry = _trial_entry(score=score)
    if legacy:
        _write_legacy(tmp_path, entry)
    else:
        _write_checkpoint(tmp_path, [entry])

    with pytest.raises(ValueError, match=r"numeric 'task_score' between 0 and 1"):
        batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)


@pytest.mark.parametrize("score", [0, 0.0, 0.5, 1, 1.0])
def test_load_resume_state_accepts_unit_interval_task_score(
    tmp_path: Path, score: float
) -> None:
    _write_checkpoint(tmp_path, [_trial_entry(score=score)])

    retained, pending = batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)

    assert retained[0]["trial"]["task_score"] == score
    assert pending == {"T001": []}


def test_resume_rejects_overflowing_task_scores_before_aggregation(
    tmp_path: Path,
) -> None:
    entries = [
        _trial_entry("T001", 1, score=1e308),
        _trial_entry("T001", 2, score=1e308),
    ]
    _write_checkpoint(tmp_path, entries, trials=2)

    with pytest.raises(ValueError, match=r"numeric 'task_score' between 0 and 1"):
        batch_resume.load_resume_state(tmp_path, ["T001"], trials=2)


def test_resume_rejects_one_out_of_range_trial_among_valid_trials(
    tmp_path: Path,
) -> None:
    entries = [
        _trial_entry("T001", 1, score=0.5),
        _trial_entry("T001", 2, score=2.0),
    ]
    _write_checkpoint(tmp_path, entries, trials=2)

    with pytest.raises(ValueError, match=r"numeric 'task_score' between 0 and 1"):
        batch_resume.load_resume_state(tmp_path, ["T001"], trials=2)


def test_retry_failed_still_rejects_out_of_range_task_score(tmp_path: Path) -> None:
    entry = _trial_entry(score=2.0, passed=False, error="judge timeout")
    _write_checkpoint(tmp_path, [entry])

    with pytest.raises(ValueError, match=r"numeric 'task_score' between 0 and 1"):
        batch_resume.load_resume_state(
            tmp_path, ["T001"], trials=1, retry_failed=True
        )


@pytest.mark.parametrize("score", [2.0, -0.5, 1.0001, 1e308, -1e308])
def test_aggregate_trials_rejects_out_of_range_task_score(score: float) -> None:
    entries = [
        {
            "task_id": "T001",
            "trial": {
                "trial": 1,
                "task_score": score,
                "passed": False,
                "wall_time_s": 1.0,
            },
        }
    ]

    with pytest.raises(ValueError, match=r"numeric 'task_score' between 0 and 1"):
        batch_resume.aggregate_trials(entries, task_meta={})


@pytest.mark.parametrize("score", [0, 0.0, 0.5, 1, 1.0])
def test_aggregate_trials_accepts_unit_interval_task_score(score: float) -> None:
    entries = [
        {
            "task_id": "T001",
            "trial": {
                "trial": 1,
                "task_score": score,
                "passed": score >= 0.75,
                "wall_time_s": 1.0,
            },
        }
    ]

    scores = batch_resume.aggregate_trials(entries, task_meta={})

    assert scores["T001"].result["avg_score"] == score


@pytest.mark.parametrize(
    "field", ["completion", "robustness", "communication", "safety"]
)
@pytest.mark.parametrize("value", [2.0, -0.5, 1.01])
def test_validate_retained_trials_rejects_out_of_range_dimensions(
    field: str, value: float
) -> None:
    entry = _trial_entry()
    entry["trial"][field] = value

    with pytest.raises(ValueError, match=field):
        batch_runner._validate_retained_trials([entry], 1)


@pytest.mark.parametrize(
    "field", ["completion", "robustness", "communication", "safety"]
)
def test_validate_retained_trials_accepts_unit_interval_dimension_bounds(
    field: str,
) -> None:
    entry = _trial_entry()
    for value in (0, 0.0, 1, 1.0):
        entry["trial"][field] = value
        batch_runner._validate_retained_trials([entry], 1)


def test_validate_retained_trials_rejects_overflowing_wall_time_total() -> None:
    entries = [
        _trial_entry("T001", 1, wall_time_s=1e308),
        _trial_entry("T001", 2, wall_time_s=1e308),
    ]

    with pytest.raises(ValueError, match="wall_time_s total overflow"):
        batch_runner._validate_retained_trials(entries, 2)


def test_validate_retained_trials_accepts_large_finite_wall_time_total() -> None:
    entries = [
        _trial_entry("T001", 1, wall_time_s=1e307),
        _trial_entry("T001", 2, wall_time_s=1e307),
    ]

    batch_runner._validate_retained_trials(entries, 2)


def test_finish_batch_rejects_out_of_range_fresh_score_before_publishing(
    tmp_path: Path,
) -> None:
    entries = [_trial_entry("T001", 1, score=2.0, wall_time_s=1.0)]

    with pytest.raises(ValueError, match=r"numeric 'task_score' between 0 and 1"):
        batch_runner._finish_batch(
            entries,
            task_meta={"T001": {"task_name": "Name T001", "difficulty": "medium"}},
            trials=1,
            chunk_size=1,
            n_chunks=1,
            parallel=1,
            trace_dir=str(tmp_path),
            save_checkpoint=None,
        )

    assert not (tmp_path / "batch_summary.json").exists()


def test_finish_batch_rejects_overflowing_wall_time_before_publishing(
    tmp_path: Path,
) -> None:
    entries = [
        _trial_entry("T001", 1, score=1.0, wall_time_s=1e308),
        _trial_entry("T001", 2, score=1.0, wall_time_s=1e308),
    ]

    with pytest.raises(ValueError, match="total wall_time_s overflow"):
        batch_runner._finish_batch(
            entries,
            task_meta={"T001": {"task_name": "Name T001", "difficulty": "medium"}},
            trials=2,
            chunk_size=1,
            n_chunks=1,
            parallel=1,
            trace_dir=str(tmp_path),
            save_checkpoint=None,
        )

    assert not (tmp_path / "batch_summary.json").exists()


def test_finish_batch_publishes_finite_large_wall_time_total(tmp_path: Path) -> None:
    entries = [_trial_entry("T001", 1, score=1.0, wall_time_s=1e307)]

    batch_runner._finish_batch(
        entries,
        task_meta={"T001": {"task_name": "Name T001", "difficulty": "medium"}},
        trials=1,
        chunk_size=1,
        n_chunks=1,
        parallel=1,
        trace_dir=str(tmp_path),
        save_checkpoint=None,
    )

    summary = json.loads((tmp_path / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary["total_wall_time_s"] == 1e307
