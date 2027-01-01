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

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

RUNNER = Path(__file__).resolve().parents[1]
ANALYZE = RUNNER / "scripts" / "analyze.py"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "archived_errored_batch_summary.json"


def _run_analyze(
    tmp_path: Path, summary: dict, *, task: dict | None = None
) -> tuple[subprocess.CompletedProcess[str], Path]:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "batch_results.json").write_text(
        json.dumps([task or {"task_id": "A"}]), encoding="utf-8"
    )
    (run_dir / "batch_summary.json").write_text(
        json.dumps(summary), encoding="utf-8"
    )
    output_dir = tmp_path / "out"
    result = subprocess.run(
        [sys.executable, str(ANALYZE), "-t", str(run_dir), "-o", str(output_dir)],
        cwd=RUNNER,
        env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return result, output_dir


def test_string_trial_score_cannot_replace_a_report_with_a_pass(tmp_path: Path) -> None:
    saved = tmp_path / "out/run/report.json"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"prior report")
    task = {
        "task_id": "A", "trials": [{"task_score": "0.0"}],
        "avg_score": 1.0, "avg_passed": True,
    }
    result, _ = _run_analyze(
        tmp_path,
        {"trials_per_task": 1, "trial_score_sum": "fsum", "avg_score": 1.0},
        task=task,
    )
    assert result.returncode == 1
    assert "invalid task_score for task 'A'" in result.stderr
    assert saved.read_bytes() == b"prior report"
    assert not (saved.parent / "summary.csv").exists()


def test_archived_verdict_cannot_replace_a_report_below_the_cutoff(tmp_path: Path) -> None:
    saved = tmp_path / "out/run/report.json"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"prior report")
    result, _ = _run_analyze(
        tmp_path,
        {"trials_per_task": 2, "trial_score_sum": "fsum"},
        task={"task_id": "A", "avg_score": 0.2, "avg_passed": True},
    )
    assert result.returncode == 1
    assert "avg_passed disagrees with avg_score for task 'A'" in result.stderr
    assert saved.read_bytes() == b"prior report"
    assert not (saved.parent / "summary.csv").exists()


@pytest.mark.parametrize(
    "summary, expected",
    [
        (json.loads(FIXTURE.read_text(encoding="utf-8")), 1),
        (
            {
                "trials_per_task": 2,
                "errored": 1,
                "pass_at_2": 1,
                "pass_hat_2": 0,
                "mean_pass_at_1": 0.5,
            },
            0,
        ),
        ({"trials_per_task": 2, "errored": 1, "mean_pass_at_1": 1.0}, 1),
        ({"trials_per_task": 2, "errored": 1, "mean_pass_at_1": 0.5}, 0),
        (
            {
                "trials_per_task": 2,
                "errored": 1,
                "pass_at_2": 1,
                "pass_hat_2": 1,
                "mean_pass_at_1": 0.5,
            },
            1,
        ),
    ],
)
def test_archived_errored_summary_bounds(
    tmp_path: Path, summary: dict, expected: int
) -> None:
    result, output_dir = _run_analyze(tmp_path, summary)
    assert result.returncode == expected, result.stderr
    if expected:
        assert "batch_summary.json" in result.stderr
        assert not (output_dir / "run" / "batch_summary.json").exists()
    else:
        assert (output_dir / "run" / "batch_summary.json").exists()


@pytest.mark.parametrize("counter", [{"errored": 0}, {"errored": 1, "pass_at_2": 1}])
def test_archived_timeout_cannot_contribute_a_pass(tmp_path: Path, counter: dict) -> None:
    previous = tmp_path / "out" / "run" / "batch_summary.json"
    previous.parent.mkdir(parents=True)
    previous.write_bytes(b"previous")
    summary = {"trials_per_task": 2, "trial_score_sum": "fsum", **counter}
    result, _ = _run_analyze(tmp_path, summary, task={"task_id": "A", "error": "timeout"})
    assert result.returncode == 1
    assert "batch_summary.json" in result.stderr
    assert previous.read_bytes() == b"previous"


def test_impossible_archived_summary_does_not_replace_existing_export(
    tmp_path: Path,
) -> None:
    output_dir = tmp_path / "out" / "run"
    output_dir.mkdir(parents=True)
    previous = output_dir / "batch_summary.json"
    previous.write_text('{"previous": true}\n', encoding="utf-8")

    result, _ = _run_analyze(tmp_path, json.loads(FIXTURE.read_text(encoding="utf-8")))

    assert result.returncode == 1
    assert "batch_summary.json" in result.stderr
    assert previous.read_text(encoding="utf-8") == '{"previous": true}\n'
