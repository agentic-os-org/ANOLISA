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

import csv
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _run_archived_export(
    tmp_path: Path, command: str, payload: str, *, preserve_existing: bool = False
) -> tuple[subprocess.CompletedProcess[str], Path]:
    trace = tmp_path / "batch"
    trace.mkdir()
    archive = trace / "batch_results.json"
    archive.write_text(payload, encoding="utf-8")
    args = [sys.executable, str(SCRIPTS / command)]
    if command == "analyze.py":
        args += ["--trace-dir", str(trace), "--output-dir", str(tmp_path / "exports")]
        output = tmp_path / "exports" / "batch" / "report.json"
    else:
        output = tmp_path / "summary.csv"
        args += ["--input", str(archive), "--format", "csv", "--output", str(output)]
    if preserve_existing:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"previous export\n")
    result = subprocess.run(
        args, cwd=tmp_path, capture_output=True, text=True, check=False, timeout=10
    )
    return result, output


@pytest.mark.parametrize("command", ["summarize_results.py", "analyze.py"])
@pytest.mark.parametrize(
    ("field", "value", "trial"),
    [
        ("avg_score", "1e400", False),
        ("pass_at_1", '"0.5"', False),
        ("pass_hat_k", "false", False),
        ("completion", "true", True),
        ("completion", '{"top":1e400}', True),
        ("task_score", "NaN", True),
        ("model_time_s", "-1e400", True),
        ("tool_time_s", "Infinity", True),
        ("other_time_s", "1" + "0" * 400, True),
        ("robustness", "[]", True),
        ("communication", "false", True),
        ("safety", '"high"', True),
    ],
    ids=[
        "avg-overflow",
        "pass-at-string",
        "pass-hat-bool",
        "completion-bool",
        "completion-object",
        "score-nan",
        "negative-overflow",
        "infinity",
        "integer-overflow",
        "robustness-array",
        "communication-bool",
        "safety-text",
    ],
)
def test_archived_export_rejects_invalid_measurements(
    tmp_path: Path, command: str, field: str, value: str, trial: bool
) -> None:
    invalid = f'"{field}":{value}'
    if trial:
        payload = '[{"task_id":"T001","trials":[{"passed":false,' + invalid + "}]}]"
    else:
        payload = '[{"task_id":"T001","trials":[{"passed":false}],' + invalid + "}]"
    result, output = _run_archived_export(
        tmp_path, command, payload, preserve_existing=True
    )

    assert result.returncode == 1, result.stderr
    assert "Traceback" not in result.stderr
    location = "task[0] ('T001')" + (".trials[0]" if trial else "")
    assert f"{location}.{field}" in result.stderr
    assert output.read_bytes() == b"previous export\n"
    if command == "analyze.py":
        assert sorted(output.parent.iterdir()) == [output]
    else:
        assert sorted(tmp_path.iterdir()) == [tmp_path / "batch", output]


@pytest.mark.parametrize("command", ["summarize_results.py", "analyze.py"])
def test_archived_export_preserves_zero_finite_and_unmeasured_values(
    tmp_path: Path, command: str
) -> None:
    payload = (
        '[{"task_id":"T001","avg_score":0,"pass_at_1":0.25,"pass_hat_k":null,'
        '"trials":[{"completion":0,"robustness":0.125,"communication":null,'
        '"passed":false}]}]'
    )
    result, output = _run_archived_export(tmp_path, command, payload)
    assert result.returncode == 0, result.stderr
    if command == "analyze.py":
        task = json.loads(output.read_text(encoding="utf-8"))["tasks"][0]
        assert task["avg_score"] == 0
        assert task["pass_at_1"] == 0.25
        assert task["pass_hat_k"] is None
        trial = task["trials"][0]
        assert trial["completion"] == 0
        assert trial["robustness"] == 0.125
        assert trial["communication"] is trial["safety"] is None
        assert trial["passed"] is False
    else:
        with output.open(encoding="utf-8", newline="") as handle:
            row = next(csv.DictReader(handle))
        assert row["Avg Score"] == "0"
        assert row["Pass@1"] == "0.25"
        assert row["PassHatK"] == "N/A"
        assert row["Completion"] == "0"
        assert row["Robustness"] == f"{0.125:.2f}"
        assert row["Communication"] == row["Safety"] == "N/A"
        assert row["Passed"] == "N"


def _analyze(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "batch_summary_analyze", SCRIPTS / "analyze.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _check(tmp_path: Path, module, data: list, summary: dict):
    path = tmp_path / "batch_summary.json"
    path.write_text(json.dumps(summary), encoding="utf-8")
    return module.checked_batch_summary(path, data)


@pytest.mark.parametrize("other", [{"trial": 3}, {"trial": True}, {"trial": 0}, {}])
def test_numbered_runner_trials_must_cover_the_declared_slots(tmp_path, monkeypatch, other):
    module = _analyze(monkeypatch)
    data = [{"task_id": "A", "trials": [{"trial": 2}, other]}]
    summary = {"trials_per_task": 2}
    _check(tmp_path, module, data, summary)  # Legacy positional fallback.
    with pytest.raises(ValueError, match="trial.*'A'"):
        _check(tmp_path, module, data, dict(summary, trial_score_sum="fsum"))


def test_check_uses_the_recorded_trial_sum_without_accepting_stale_scores(
    tmp_path, monkeypatch
):
    module = _analyze(monkeypatch)
    scores = [0.7498, 0.75, 0.7499, 0.7501]
    trials = [{"task_score": s, "passed": s >= 0.75} for s in scores]
    data = [{"task_id": "boundary", "trials": trials}]
    summary = {"trials_per_task": 4, "mean_pass_at_1": 0.5, "avg_score": 0.75}
    summary["trial_score_sum"] = "fsum"
    _check(tmp_path, module, data, summary)
    with pytest.raises(ValueError, match="avg_score"):
        _check(tmp_path, module, data, dict(summary, avg_score=0.7499))
    with pytest.raises(ValueError, match="trial_score_sum"):
        _check(tmp_path, module, data, dict(summary, trial_score_sum="unknown"))

    # Older batches used the running interpreter's built-in sum.
    del summary["trial_score_sum"]
    summary["avg_score"] = round(sum(scores) / len(scores), 4)
    _check(tmp_path, module, data, summary)


@pytest.mark.parametrize("field", ["avg_score", "avg_passed"])
def test_swapped_grades_preserve_the_batch_average(tmp_path, monkeypatch, field):
    module = _analyze(monkeypatch)
    data = [
        {
            "task_id": "A",
            "avg_score": 0.9,
            "avg_passed": True,
            "trials": [{"task_score": 0.9, "passed": True}],
        },
        {
            "task_id": "B",
            "avg_score": 0.1,
            "avg_passed": False,
            "trials": [{"task_score": 0.1, "passed": False}],
        },
    ]
    summary = {
        "trials_per_task": 1,
        "mean_pass_at_1": 0.5,
        "avg_score": 0.5,
        "trial_score_sum": "fsum",
        "task_mean_sum": "fsum",
    }
    _check(tmp_path, module, data, summary)
    data[0][field], data[1][field] = data[1][field], data[0][field]
    with pytest.raises(ValueError, match=f"{field}.*task 'A'"):
        _check(tmp_path, module, data, summary)

    # Unmarked native archives need not use the runner's scoring rule.
    del summary["trial_score_sum"]
    _check(tmp_path, module, data, summary)


def test_task_verdict_uses_rounded_valid_scores_even_in_a_partial_batch(
    tmp_path, monkeypatch
):
    module = _analyze(monkeypatch)
    task = {
        "task_id": "A",
        "trials": [{"task_score": 0.74999}, {"error": "timeout", "task_score": 0}],
        "avg_score": 0.75,
        "avg_passed": True,
    }
    data = [{"task_id": "B"}, task]
    summary = {"trials_per_task": 2, "trial_score_sum": "fsum"}
    _check(tmp_path, module, data, summary)
    task["avg_passed"] = False
    with pytest.raises(ValueError, match="avg_passed"):
        _check(tmp_path, module, data, summary)

    # A missing score leaves the task verdict undecidable.
    del task["trials"][0]["task_score"]
    _check(tmp_path, module, data, summary)


@pytest.mark.parametrize(("field", "stale"), [("avg_score", 1.0), ("avg_passed", True)])
def test_all_errored_trials_rule_out_a_passing_grade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, stale: float | bool
) -> None:
    module = _analyze(monkeypatch)
    task = {
        "task_id": "failed",
        "trials": [{"error": "timeout"}, {"error": "offline", "task_score": 1.0}],
        "avg_score": 0.0,
        "avg_passed": False,
    }
    summary = {"trials_per_task": 2, "trial_score_sum": "fsum"}
    _check(tmp_path, module, [task], summary)

    task[field] = stale
    with pytest.raises(ValueError, match=f"{field}.*task 'failed'"):
        _check(tmp_path, module, [task], summary)

    # Without trial rows or the runner's scoring convention, the grade is unknown.
    _check(tmp_path, module, [dict(task, trials=[])], summary)
    _check(tmp_path, module, [task], {"trials_per_task": 2})


@pytest.mark.parametrize("keep_first", [True, False])
def test_pass_counts_cannot_restore_an_archived_task_mean(
    tmp_path, monkeypatch, keep_first
):
    module = _analyze(monkeypatch)
    first = {"passed": True, "task_score": 0.75}
    detail = [first, first] if keep_first else []
    data = [
        {"task_id": "A", "avg_score": 0.75, "trials": detail},
        {"task_id": "B", "avg_score": 0.9001},
    ]
    # B scored 0.9 and 0.9001. Its rounded mean cannot replace 0.90005
    # when computing the batch score, even though all four passes are known.
    summary = {
        "trials_per_task": 2,
        "pass_at_2": 2,
        "pass_hat_2": 2,
        "mean_pass_at_1": 1.0,
        "avg_score": 0.825,
    }
    payload, _ = _check(tmp_path, module, data, summary)
    assert json.loads(payload) == summary
    with pytest.raises(ValueError, match="avg_score"):
        _check(tmp_path, module, data, dict(summary, avg_score=True))
    with pytest.raises(ValueError, match="mean_pass_at_1"):
        _check(tmp_path, module, data, dict(summary, mean_pass_at_1=0.75))


@pytest.mark.parametrize("rate", [0.25, 0.5, 0.0])
def test_partial_mean_requires_whole_passes(tmp_path, monkeypatch, rate):
    module = _analyze(monkeypatch)
    data = [{"task_id": "A", "trials": [{"passed": False}, {}]}]
    summary = {"trials_per_task": 2, "mean_pass_at_1": rate}
    if rate == 0.25:
        with pytest.raises(ValueError, match="mean_pass_at_1"):
            _check(tmp_path, module, data, summary)
    else:
        _check(tmp_path, module, data, summary)


def test_runner_score_needs_all_scores_but_no_verdicts(tmp_path, monkeypatch):
    module = _analyze(monkeypatch)
    data = [
        {"task_id": "A", "trials": [{"task_score": 0.6}, {"error": "timeout"}]},
        {"task_id": "B", "trials": [{"task_score": 1.0}, {"task_score": 0.8}]},
    ]
    summary = {"trials_per_task": 2, "trial_score_sum": "fsum", "avg_score": 0.75}
    _check(tmp_path, module, data, summary)
    summary["avg_score"] = 0.8  # Pooling all three trials would give 0.8.
    with pytest.raises(ValueError, match="avg_score"):
        _check(tmp_path, module, data, summary)
    _check(tmp_path, module, data, {"trials_per_task": 2, "avg_score": 0.8})
    data[1]["trials"][0].clear()
    _check(tmp_path, module, data, summary)


def test_partial_mean_uses_all_tasks_and_allows_roundoff(tmp_path, monkeypatch):
    module = _analyze(monkeypatch)
    data = [{"task_id": "A", "trials": [{}, {}, {}]}, {"task_id": "B"}]
    summary = {"trials_per_task": 3, "mean_pass_at_1": (1 - 2 / 3) / 2}
    _check(tmp_path, module, data, summary)
    with pytest.raises(ValueError, match="mean_pass_at_1"):
        _check(tmp_path, module, data, {**summary, "mean_pass_at_1": 0.25})


def test_task_only_mean_with_large_trial_count(tmp_path, monkeypatch):
    module = _analyze(monkeypatch)
    summary = {"trials_per_task": 10**310, "mean_pass_at_1": 0.5}
    _check(tmp_path, module, [{"task_id": "A"}], summary)


@pytest.mark.parametrize("tasks", [1, 2])
def test_task_only_mean_can_round_past_a_pass_bound(tmp_path, monkeypatch, tasks):
    module = _analyze(monkeypatch)
    k = 10**20
    data = [{"task_id": str(i)} for i in range(tasks)]
    # One task has both passes and failures. A second task, if present,
    # passes every trial. The upper and lower bounds round to 1 and 0.5.
    passes = k - 1 if tasks == 1 else k + 1
    summary = {
        "trials_per_task": k,
        f"pass_at_{k}": tasks,
        f"pass_hat_{k}": tasks - 1,
        "mean_pass_at_1": passes / (tasks * k),
    }
    _check(tmp_path, module, data, summary)
    with pytest.raises(ValueError, match="mean_pass_at_1"):
        _check(tmp_path, module, data, dict(summary, mean_pass_at_1=0.0))


def test_rejects_all_pass_count_above_any_pass_count(tmp_path, monkeypatch):
    module = _analyze(monkeypatch)
    data = [{"task_id": "A", "trials": [{}, {}]}]
    summary = {"trials_per_task": 2, "pass_at_2": 0, "pass_hat_2": 1}
    with pytest.raises(ValueError, match="pass_hat_2"):
        _check(tmp_path, module, data, summary)


def test_rejects_mean_above_implied_pass_maximum(tmp_path, monkeypatch):
    module = _analyze(monkeypatch)
    data = [{"task_id": "A", "trials": [{}, {}]}]
    summary = {
        "trials_per_task": 2,
        "pass_at_2": 1,
        "pass_hat_2": 0,
        "mean_pass_at_1": 0.75,
    }
    with pytest.raises(ValueError, match="mean_pass_at_1"):
        _check(tmp_path, module, data, summary)


def test_rejects_mean_below_implied_pass_minimum(tmp_path, monkeypatch):
    module = _analyze(monkeypatch)
    data = [{"task_id": "A", "trials": [{}, {}]}]
    summary = {
        "trials_per_task": 2,
        "pass_at_2": 1,
        "pass_hat_2": 0,
        "mean_pass_at_1": 0.25,
    }
    with pytest.raises(ValueError, match="mean_pass_at_1"):
        _check(tmp_path, module, data, summary)


def test_accepts_mean_at_implied_bound_for_partial_archive(tmp_path, monkeypatch):
    module = _analyze(monkeypatch)
    data = [{"task_id": "A", "trials": [{}, {}]}, {"task_id": "B"}]
    summary = {
        "trials_per_task": 2,
        "pass_at_2": 1,
        "pass_hat_2": 1,
        "mean_pass_at_1": 0.5,
    }
    _check(tmp_path, module, data, summary)


def test_accepts_partial_report_with_one_counter(tmp_path, monkeypatch):
    module = _analyze(monkeypatch)
    data = [{"task_id": "A", "trials": [{}, {}]}]
    for summary in (
        {"trials_per_task": 2, "pass_at_2": 1},
        {"trials_per_task": 2, "pass_hat_2": 1},
    ):
        _check(tmp_path, module, data, summary)


def test_mixed_task_needs_its_own_pass_at_slot(tmp_path, monkeypatch):
    module = _analyze(monkeypatch)
    data = [
        {"task_id": "A", "trials": [{"passed": True}, {"passed": False}]},
        {"task_id": "B", "trials": [{}, {}]},
    ]
    summary = {"trials_per_task": 2, "pass_at_2": 1, "pass_hat_2": 1}
    with pytest.raises(ValueError, match="pass_at_2"):
        _check(tmp_path, module, data, summary)
    _check(tmp_path, module, data, dict(summary, pass_at_2=2, mean_pass_at_1=0.75))


@pytest.mark.parametrize(
    ("observed", "counts", "impossible", "boundary"),
    [
        ([True, True, False], {"pass_at_3": 2, "pass_hat_3": 0}, 2, 3),
        ([False, False, True], {"pass_at_3": 2, "pass_hat_3": 0}, 4, 3),
        ([True, True, False], {"pass_at_3": 1}, 3, 2),
        ([False, False, True], {"pass_hat_3": 1}, 3, 4),
    ],
)
def test_mean_respects_passes_per_task(tmp_path, monkeypatch, observed, counts, impossible, boundary):
    module = _analyze(monkeypatch)
    data = [{"task_id": "A", "trials": [{"passed": p} for p in observed]}, {"task_id": "B"}]
    summary = {"trials_per_task": 3, **counts}
    with pytest.raises(ValueError, match="mean_pass_at_1"):
        _check(tmp_path, module, data, dict(summary, mean_pass_at_1=impossible / 6))
    _check(tmp_path, module, data, dict(summary, mean_pass_at_1=boundary / 6))


def test_all_pass_can_complete_the_task_with_most_known_passes(tmp_path, monkeypatch):
    module = _analyze(monkeypatch)
    data = [
        {"task_id": "A", "trials": [{"passed": True}, {}, {}]},
        {"task_id": "B", "trials": [{"passed": True}, {"passed": True}, {}]},
        {"task_id": "C"},
    ]
    summary = {"trials_per_task": 3, "pass_at_3": 3, "pass_hat_3": 1}
    _check(tmp_path, module, data, dict(summary, mean_pass_at_1=5 / 9))


def test_one_trial_has_identical_pass_counts(tmp_path, monkeypatch):
    module = _analyze(monkeypatch)
    summary = {"trials_per_task": 1, "pass_at_1": 1, "pass_hat_1": 0}
    with pytest.raises(ValueError, match="pass_at_1"):
        _check(tmp_path, module, [{"task_id": "A", "trials": [{}]}], summary)


def test_rejects_counts_incompatible_with_observed_trials(tmp_path, monkeypatch):
    module = _analyze(monkeypatch)
    data = [{"task_id": "A", "trials": [{"passed": True}, {"passed": False}]}]
    summary = {"trials_per_task": 2, "pass_at_2": 1, "pass_hat_2": 1}
    with pytest.raises(ValueError, match="pass_hat_2"):
        _check(tmp_path, module, data, summary)


@pytest.mark.parametrize("field", ["pass_at_1", "pass_hat_k"])
def test_swapped_pass_estimates_keep_batch_totals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    module = _analyze(monkeypatch)
    data = [
        {"task_id": "A", "trials": [{"passed": True}] * 2, field: 1},
        {"task_id": "B", "trials": [{"passed": False}] * 2, field: 0},
    ]
    summary = {
        "trials_per_task": 2,
        "trial_score_sum": "fsum",
        "pass_at_2": 1,
        "pass_hat_2": 1,
        "mean_pass_at_1": 0.5,
    }
    _check(tmp_path, module, data, summary)
    data[0][field], data[1][field] = data[1][field], data[0][field]
    with pytest.raises(ValueError, match=f"{field}.*task 'A'"):
        _check(tmp_path, module, data, summary)

    # Unmarked archives can use other estimators.
    del summary["trial_score_sum"]
    _check(tmp_path, module, data, summary)


def test_partial_estimates_must_describe_the_same_pass_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _analyze(monkeypatch)
    task = {
        "task_id": "A",
        "trials": [{"passed": True}, {}, {"error": "timeout", "passed": True}],
        "pass_at_1": 1 / 3,
        "pass_hat_k": (2 / 3) ** 3,
    }
    summary = {"trials_per_task": 3, "trial_score_sum": "fsum"}
    with pytest.raises(ValueError, match="pass_hat_k"):
        _check(tmp_path, module, [task], summary)

    task["pass_at_1"] = None
    _check(tmp_path, module, [task], summary)
    with pytest.raises(ValueError, match="mean_pass_at_1"):
        _check(tmp_path, module, [task], dict(summary, mean_pass_at_1=1 / 3))
    task["pass_hat_k"] = 1
    with pytest.raises(ValueError, match="pass_hat_k"):
        _check(tmp_path, module, [task], summary)


@pytest.mark.parametrize("rate", [True, "0.5", -1, 0.25, float("nan")])
def test_estimate_requires_a_whole_number_of_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rate: object
) -> None:
    task = {"task_id": "A", "trials": [{}, {}], "pass_at_1": rate}
    summary = {"trials_per_task": 2, "trial_score_sum": "fsum"}
    with pytest.raises(ValueError, match="pass_at_1"):
        _check(tmp_path, _analyze(monkeypatch), [task], summary)


def test_rounded_zero_power_can_still_represent_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = {"task_id": "A", "trials": [{}] * 1200, "pass_hat_k": 0.0}
    summary = {
        "trials_per_task": 1200,
        "trial_score_sum": "fsum",
        "mean_pass_at_1": 0.5,
    }
    _check(tmp_path, _analyze(monkeypatch), [task], summary)
