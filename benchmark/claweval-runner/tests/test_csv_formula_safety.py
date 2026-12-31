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

"""Report CSV cells never start spreadsheet apps with a formula."""

from __future__ import annotations

import csv
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import report_formatting


def _run(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )


def _csv_rows(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text)))


def _write_task(tasks: Path, task_id: str = "T001") -> None:
    task = tasks / task_id
    task.mkdir(parents=True)
    (task / "task.yaml").write_text(
        f"task_id: {task_id}\ntask_name: Demo\n", encoding="utf-8"
    )


def _write_trace(traces: Path, task_id: str = "T001") -> None:
    traces.mkdir(parents=True, exist_ok=True)
    events = [
        {"type": "trace_start", "task_id": task_id},
        {
            "type": "grading_result",
            "task_id": task_id,
            "passed": True,
            "task_score": 1,
            "scores": {},
        },
        {"type": "trace_end"},
    ]
    (traces / f"{task_id}_a.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("=1+1", "'=1+1"),
        ("+cmd|' /C calc'!A0", "'+cmd|' /C calc'!A0"),
        ("-2+3", "'-2+3"),
        ("@SUM(A1)", "'@SUM(A1)"),
        ("  =HYPERLINK(1)", "'  =HYPERLINK(1)"),
        ("\t=1+1", "'\t=1+1"),
        ("\r=1+1", "'\r=1+1"),
    ],
)
def test_csv_safe_cell_neutralizes_formula_prefixes(cell: str, expected: str) -> None:
    assert report_formatting.csv_safe_cell(cell) == expected


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("-0.5", "-0.5"),
        ("+1e-3", "+1e-3"),
        ("  2  ", "  2  "),
        ("T001", "T001"),
        ("'-1", "'-1"),
        ("", ""),
        (None, ""),
        (-3, "-3"),
        (1.5, "1.5"),
    ],
)
def test_csv_safe_cell_preserves_numbers_and_plain_text(
    cell: object, expected: str
) -> None:
    assert report_formatting.csv_safe_cell(cell) == expected


def test_render_csv_neutralizes_text_and_keeps_numeric_cells() -> None:
    rows = [
        ["Task ID", "Task Score", "Passed", "Failure Reason"],
        ["=1+1", "-0.5", "Y", "@SUM(A1)"],
    ]

    parsed = _csv_rows(report_formatting.render_csv(rows))

    assert parsed[1] == ["'=1+1", "-0.5", "Y", "'@SUM(A1)"]


def test_summarize_results_csv_neutralizes_task_cells(tmp_path: Path) -> None:
    batch = tmp_path / "batch.json"
    batch.write_text(
        json.dumps(
            [
                {
                    "task_id": "=1+1",
                    "task_name": "=2+2",
                    "avg_score": 1,
                    "avg_passed": True,
                    "trials": [{"trace": "T001_a.jsonl", "passed": True, "task_score": 1}],
                }
            ]
        ),
        encoding="utf-8",
    )
    reports = tmp_path / "reports"
    reports.mkdir()

    run = _run(
        "summarize_results.py", "--input", str(batch),
        "--report-dir", str(reports), "--format", "csv",
    )

    assert run.returncode == 0, run.stderr
    row = _csv_rows(run.stdout)[1]
    assert row[0] == "'=1+1"
    assert row[1] == "'=2+2"
    assert "1" in row and "Y" in row


def test_analyze_summary_csv_neutralizes_task_cells(tmp_path: Path) -> None:
    tasks, traces, output = tmp_path / "tasks", tmp_path / "traces", tmp_path / "out"
    _write_task(tasks)
    _write_trace(traces)
    (traces / "batch_results.json").write_text(
        json.dumps(
            [
                {
                    "task_id": "=1+1",
                    "task_name": "=2+2",
                    "avg_score": 1,
                    "avg_passed": True,
                    "trials": [{"trace": "T001_a.jsonl", "passed": True, "task_score": 1}],
                }
            ]
        ),
        encoding="utf-8",
    )
    config = tmp_path / "config.yaml"
    config.write_text("defaults: {}\n", encoding="utf-8")

    run = _run(
        "analyze.py", "--config", str(config),
        "--tasks-dir", str(tasks), "--trace-dir", str(traces),
        "--output-dir", str(output), "--judge-model", "fixture",
        "--judge-api-key", "fixture",
    )

    assert run.returncode == 0, run.stderr
    (summary_csv,) = list(output.rglob("summary.csv"))
    rows = _csv_rows(summary_csv.read_text(encoding="utf-8"))
    assert rows[0][:2] == ["Task ID", "Task Name"]
    assert rows[1][0] == "'=1+1"
    assert rows[1][1] == "'=2+2"


def test_compare_batch_results_csv_keeps_numeric_deltas(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.json"
    candidate = tmp_path / "candidate.json"
    task = {
        "task_id": "=1+1",
        "avg_score": 1.0,
        "avg_passed": True,
        "trials": [{"trace": "T001_a.jsonl", "passed": True, "task_score": 1.0}],
    }
    baseline.write_text(json.dumps([task]), encoding="utf-8")
    task["avg_score"] = 0.5
    task["avg_passed"] = False
    task["trials"][0]["task_score"] = 0.5
    task["trials"][0]["passed"] = False
    candidate.write_text(json.dumps([task]), encoding="utf-8")

    run = _run(
        "compare_batch_results.py",
        "--baseline", str(baseline), "--candidate", str(candidate),
    )

    assert run.returncode == 0, run.stderr
    header, row = _csv_rows(run.stdout)[:2]
    assert row[header.index("task_id")] == "'=1+1"
    assert row[header.index("score_delta")] == "-0.5"
    assert row[header.index("candidate_score")] == "0.5"


def test_compare_session_trace_tokens_csv_neutralizes_run_name(tmp_path: Path) -> None:
    run_dir = tmp_path / "=1+1"
    (run_dir / "sessions").mkdir(parents=True)
    session = {"type": "message", "message": {"role": "assistant", "usage": {"input": 11, "output": 2}}}
    (run_dir / "sessions" / "T001.session.jsonl").write_text(
        json.dumps(session) + "\n", encoding="utf-8"
    )
    trace = [
        {"type": "trace_start", "task_id": "T001"},
        {"type": "message", "message": {"role": "assistant"}, "usage": {"input_tokens": 11, "output_tokens": 2}},
        {"type": "trace_end", "model_input_tokens": 11, "model_output_tokens": 2},
    ]
    (run_dir / "T001.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in trace), encoding="utf-8"
    )
    output = tmp_path / "audit.csv"

    run = _run(
        "compare_session_trace_tokens.py", "--root", str(tmp_path),
        "--run", "=1+1", "--csv", str(output),
    )

    assert run.returncode == 0, run.stderr
    header, row = _csv_rows(output.read_text(encoding="utf-8"))[:2]
    assert row[header.index("run")] == "'=1+1"
    assert row[header.index("trial")] == "T001"
    assert row[header.index("status")] == "ok"
    assert row[header.index("session_input")] == "11"
