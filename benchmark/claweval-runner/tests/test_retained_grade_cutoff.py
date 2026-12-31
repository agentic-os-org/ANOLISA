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

"""Retained task averages must still agree with the runner's 0.75 cutoff."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def run_analyze(source: Path, output: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "analyze.py"),
            "--trace-dir", str(source),
            "--output-dir", str(output),
        ],
        capture_output=True,
        check=False,
        timeout=60,
    )


def write_batch(source: Path, task: dict, summary: dict | None = None) -> None:
    source.mkdir(parents=True, exist_ok=True)
    (source / "batch_results.json").write_text(json.dumps([task]), encoding="utf-8")
    if summary is not None:
        (source / "batch_summary.json").write_text(
            json.dumps(summary), encoding="utf-8"
        )


@pytest.mark.parametrize(
    "task",
    [
        {"task_id": "A", "avg_score": 0.2, "avg_passed": True},
        {"task_id": "A", "avg_score": 0.75, "avg_passed": False},
        {
            "task_id": "A",
            "avg_score": 0.2,
            "avg_passed": True,
            "trials": [{"passed": True}, {"passed": False}],
        },
        {
            "task_id": "A",
            "avg_score": 0.75,
            "avg_passed": False,
            "trials": [{"passed": False}, {"passed": False}],
        },
    ],
)
def test_analyzer_rejects_conflicting_retained_grades(
    tmp_path: Path, task: dict
) -> None:
    source = tmp_path / "batch"
    summary = {"trials_per_task": 2, "trial_score_sum": "fsum"}
    write_batch(source, {"task_id": "A", "avg_score": 0.75, "avg_passed": True}, summary)
    output = tmp_path / "out"
    assert run_analyze(source, output).returncode == 0
    exported = [output / "batch" / name for name in ("report.json", "summary.csv", "summary.txt")]
    before = [path.read_bytes() for path in exported]

    write_batch(source, task, summary)
    result = run_analyze(source, output)
    assert result.returncode == 1
    assert b"avg_score" in result.stderr
    assert b"avg_passed" in result.stderr
    assert b"task 'A'" in result.stderr
    assert b"Traceback" not in result.stderr
    assert [path.read_bytes() for path in exported] == before


@pytest.mark.parametrize(
    ("avg_score", "avg_passed"),
    [(0.2, False), (0.75, True), (1.0, True)],
)
def test_analyzer_accepts_consistent_retained_grades(
    tmp_path: Path, avg_score: float, avg_passed: bool
) -> None:
    source = tmp_path / "batch"
    task = {"task_id": "A", "avg_score": avg_score, "avg_passed": avg_passed}
    write_batch(source, task, {"trials_per_task": 2, "trial_score_sum": "fsum"})
    output = tmp_path / "out"
    result = run_analyze(source, output)
    assert result.returncode == 0, result.stderr
    report = json.loads((output / "batch/report.json").read_text(encoding="utf-8"))
    assert report["tasks"][0]["overall_passed"] is avg_passed
    assert report["summary"]["pass_rate"] == (100.0 if avg_passed else 0.0)


@pytest.mark.parametrize(
    ("avg_score", "avg_passed", "expected"),
    [(0.2, True, False), (0.75, False, False), (0.2, False, True), (0.75, True, True)],
)
def test_phase2_rejects_conflicting_retained_grades_without_scores(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    avg_score: float,
    avg_passed: bool,
    expected: bool,
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import run_integration_test as integration

    run = tmp_path / "run"
    run.mkdir()
    task = {
        "task_id": "T001",
        "trials": [{"passed": True}, {"passed": False}],
        "avg_score": avg_score,
        "avg_passed": avg_passed,
    }
    summary = {
        "trials_per_task": 2,
        "trial_score_sum": "fsum",
        "pass_at_2": 1,
        "pass_hat_2": 0,
        "mean_pass_at_1": 0.5,
    }
    (run / "batch_results.json").write_text(json.dumps([task]), encoding="utf-8")
    (run / "batch_summary.json").write_text(json.dumps(summary), encoding="utf-8")

    assert integration._check_batch_artifacts(run, ["T001"], 2) is expected
    if not expected:
        assert "avg_score and avg_passed disagree for task 'T001'" in capsys.readouterr().out
