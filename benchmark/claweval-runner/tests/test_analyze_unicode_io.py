# SPDX-License-Identifier: Apache-2.0
"""Archived ClawEval batches retain Unicode titles regardless of locale encoding."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/analyze.py"
TITLE = "邮件 € 😀"


def write_batch(trace_dir: Path, title: str, *, escaped: bool) -> None:
    trace_dir.mkdir(parents=True, exist_ok=True)
    (trace_dir / "batch_results.json").write_text(
        json.dumps(
            [
                {
                    "task_id": "T001",
                    "task_name": title,
                    "difficulty": "hard",
                    "trials": [{"trace": "T001_abc.jsonl", "passed": False}],
                },
            ],
            ensure_ascii=escaped,
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize("omit", ["verdicts", "rate"])
def test_partial_pass_metadata_cannot_hide_a_stale_average(tmp_path: Path, omit: str) -> None:
    src, out = tmp_path / "batch", tmp_path / "out"
    src.mkdir()
    trials = [{"task_score": 0.9}, {"task_score": 0.7}]
    summary = {
        "trials_per_task": 2,
        "trial_score_sum": "fsum",
        "task_mean_sum": "fsum",
        "avg_score": 0.8,
    }
    if omit == "verdicts":
        summary["mean_pass_at_1"] = 0.5
    else:
        trials[0]["passed"], trials[1]["passed"] = True, False
    data = [{"task_id": "A", "avg_score": 0.8, "trials": trials}]
    (src / "batch_results.json").write_text(json.dumps(data))
    path = src / "batch_summary.json"
    path.write_text(json.dumps(summary))
    assert run_analyze(src, out).returncode == 0
    exported = out / "batch/batch_summary.json"
    previous = exported.read_bytes()

    path.write_text(json.dumps(dict(summary, avg_score=0.2)))
    result = run_analyze(src, out)
    assert result.returncode == 1
    assert b"avg_score" in result.stderr and b"Traceback" not in result.stderr
    assert exported.read_bytes() == previous


def run_analyze(trace_dir: Path, output_dir: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--trace-dir",
            str(trace_dir),
            "--output-dir",
            str(output_dir),
        ],
        env={
            **os.environ,
            "PYTHONUTF8": "0",
            "PYTHONCOERCECLOCALE": "0",
            "PYTHONIOENCODING": "ascii",
            "LC_ALL": "C",
        },
        capture_output=True,
        check=False,
        timeout=60,
    )


@pytest.mark.parametrize("escaped", [True, False])
def test_archived_batch_reports_retain_unicode_title(
    tmp_path: Path, escaped: bool
) -> None:
    trace_dir = tmp_path / "traces" / "archived-batch"
    write_batch(trace_dir, TITLE, escaped=escaped)
    output_dir = tmp_path / "results"

    result = run_analyze(trace_dir, output_dir)

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    produced = output_dir / "archived-batch"
    assert TITLE in (produced / "summary.txt").read_text(encoding="utf-8")
    assert TITLE in (produced / "summary.csv").read_text(encoding="utf-8")
    report = json.loads((produced / "report.json").read_text(encoding="utf-8"))
    assert report["tasks"][0]["task_name"] == TITLE


@pytest.mark.parametrize(
    ("batch", "output"), [("batch", "报告"), ("归档 😀", "results")]
)
def test_archived_batch_paths_survive_ascii_locale(
    tmp_path: Path, batch: str, output: str
) -> None:
    trace_dir = tmp_path / batch
    write_batch(trace_dir, TITLE, escaped=False)
    destination = tmp_path / output

    result = run_analyze(trace_dir, destination)

    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    produced = destination / batch
    report = json.loads((produced / "report.json").read_text(encoding="utf-8"))
    assert report["trace_name"] == batch
    listing = result.stdout.decode("utf-8")
    for name in ("summary.txt", "summary.csv", "report.json", "reports"):
        assert str(produced / name) in listing


def test_missing_trial_measurements_do_not_erase_reported_usage(tmp_path: Path) -> None:
    src, out = tmp_path / "batch", tmp_path / "out"
    src.mkdir()
    trials = [
        {"input_tokens": 31, "output_tokens": 11, "wall_time_s": 2.5},
        {"input_tokens": None, "output_tokens": None, "wall_time_s": None},
        {},
    ]
    (src / "batch_results.json").write_text(json.dumps([{"task_id": "T", "trials": trials}]))
    result = run_analyze(src, out)
    assert result.returncode == 0, result.stderr
    report = json.loads((out / "batch/report.json").read_text(encoding="utf-8"))
    assert report["summary"]["total_tokens"] == 42
    assert report["summary"]["total_time_s"] == 2.5
    assert report["tasks"][0]["trials"][1]["input_tokens"] is None


@pytest.mark.parametrize(
    ("field", "value"),
    [("input_tokens", -5), ("output_tokens", True), ("input_tokens", 1.25),
     ("wall_time_s", -1), ("wall_time_s", float("inf")), ("wall_time_s", "1")],
)
def test_invalid_measurements_preserve_existing_export(tmp_path: Path, field: str, value: object) -> None:
    src, out = tmp_path / "batch", tmp_path / "out"
    src.mkdir()
    (out / "batch").mkdir(parents=True)
    saved = out / "batch/report.json"
    saved.write_bytes(b"previous report")
    data = [{"task_id": "T", "trials": [{}, {field: value}]}]
    (src / "batch_results.json").write_text(json.dumps(data))
    result = run_analyze(src, out)
    assert result.returncode != 0
    assert f"task[0].trials[1].{field}".encode() in result.stderr
    assert b"Traceback" not in result.stderr
    assert saved.read_bytes() == b"previous report"
    assert not (out / "batch/summary.csv").exists()


@pytest.mark.parametrize(
    ("field", "literal"),
    [
        ("input_tokens", "8.0000000000000001"),
        ("output_tokens", "-1e-400"),
        ("input_tokens", "1e-400"),
        ("output_tokens", "9007199254740992.5"),
    ],
)
def test_rounded_tokens_cannot_replace_a_report(
    tmp_path: Path, field: str, literal: str
) -> None:
    src, out = tmp_path / "batch", tmp_path / "out"
    src.mkdir()
    (out / "batch").mkdir(parents=True)
    saved = out / "batch/report.json"
    saved.write_bytes(b"previous report")
    (src / "batch_results.json").write_text(
        '[{"task_id":"T","trials":[{},{"' + field + '":' + literal + "}]}]",
        encoding="utf-8",
    )
    result = run_analyze(src, out)
    assert result.returncode == 1
    assert f"task[0].trials[1].{field}".encode() in result.stderr
    assert b"Traceback" not in result.stderr
    assert saved.read_bytes() == b"previous report"
    assert not (out / "batch/summary.csv").exists()


def test_report_preserves_whole_token_literals(tmp_path: Path) -> None:
    src, out = tmp_path / "batch", tmp_path / "out"
    src.mkdir()
    (src / "batch_results.json").write_text(
        '[{"task_id":"T","trials":[{"input_tokens":9007199254740993.0,'
        '"output_tokens":8.1e1,"wall_time_s":2.5,"task_score":0.75}]}]',
        encoding="utf-8",
    )
    result = run_analyze(src, out)
    assert result.returncode == 0, result.stderr
    report = json.loads((out / "batch/report.json").read_text(encoding="utf-8"))
    trial = report["tasks"][0]["trials"][0]
    assert trial["input_tokens"] == 9007199254740993
    assert trial["output_tokens"] == 81
    assert trial["task_score"] == 0.75
    assert report["summary"]["total_tokens"] == 9007199254741074
    assert report["summary"]["total_time_s"] == 2.5


def test_repeated_pass_cannot_replace_an_export(tmp_path: Path) -> None:
    src, out = tmp_path / "batch", tmp_path / "out"
    src.mkdir()
    results = src / "batch_results.json"
    summary = {"trials_per_task": 2, "trial_score_sum": "fsum", "pass_hat_2": 1}
    (src / "batch_summary.json").write_text(json.dumps(summary))
    trials = [{"trial": n, "passed": True, "task_score": 1.0} for n in (2, 1)]
    data = [{"task_id": "T1", "trials": trials}]
    results.write_text(json.dumps(data))
    assert run_analyze(src, out).returncode == 0
    exports = [out / "batch" / name for name in ("report.json", "summary.csv", "summary.txt")]
    before = [path.read_bytes() for path in exports]
    assert [t["trial"] for t in json.loads(before[0])["tasks"][0]["trials"]] == [2, 1]

    trials[0] = trials[1]
    results.write_text(json.dumps(data))
    result = run_analyze(src, out)
    assert result.returncode != 0
    assert b"trial" in result.stderr and b"T1" in result.stderr
    assert b"Traceback" not in result.stderr
    assert [path.read_bytes() for path in exports] == before
