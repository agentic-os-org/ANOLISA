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
