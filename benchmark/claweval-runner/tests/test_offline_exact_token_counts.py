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

"""Offline batch exports keep whole token counts exact and reject fractions."""

import csv
import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def run_tool(script: str, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), *arguments],
        capture_output=True,
        check=False,
        timeout=60,
    )


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
@pytest.mark.parametrize("count", ["8.0000000000000001", "-1e-400", "1e-400"])
def test_fractional_token_counts_are_rejected_before_export(
    tmp_path: Path, field: str, count: str
) -> None:
    source = tmp_path / "batch"
    source.mkdir()
    results = source / "batch_results.json"
    results.write_text(
        '[{"task_id":"A","trials":[{"' + field + '":' + count + "}]}]",
        encoding="utf-8",
    )

    summary = tmp_path / "summary.csv"
    summary.write_text("previous summary", encoding="utf-8")
    exported = run_tool(
        "summarize_results.py",
        "--input", str(results),
        "--format", "csv",
        "--output", str(summary),
    )
    assert exported.returncode == 1
    assert field.encode() in exported.stderr
    assert b"Traceback" not in exported.stderr
    assert summary.read_text(encoding="utf-8") == "previous summary"

    output = tmp_path / "out"
    previous = output / "batch"
    previous.mkdir(parents=True)
    report = previous / "report.json"
    report.write_text("previous report", encoding="utf-8")
    analyzed = run_tool(
        "analyze.py", "--trace-dir", str(source), "--output-dir", str(output)
    )
    assert analyzed.returncode == 1
    assert field.encode() in analyzed.stderr
    assert b"Traceback" not in analyzed.stderr
    assert report.read_text(encoding="utf-8") == "previous report"
    assert not (previous / "summary.csv").exists()


def test_whole_token_counts_keep_exact_values_and_totals(tmp_path: Path) -> None:
    source = tmp_path / "batch"
    source.mkdir()
    results = source / "batch_results.json"
    results.write_text(
        '[{"task_id":"A","trials":['
        '{"input_tokens":9007199254740993.0,"output_tokens":0.0},'
        '{"input_tokens":2.0,"output_tokens":1.0}]}]',
        encoding="utf-8",
    )

    exported = run_tool(
        "summarize_results.py", "--input", str(results), "--format", "csv"
    )
    assert exported.returncode == 0, exported.stderr
    rows = list(csv.DictReader(io.StringIO(exported.stdout.decode("utf-8"))))
    assert [row["Input Toks"] for row in rows] == ["9007199254740993", "2"]
    assert [row["Output Toks"] for row in rows] == ["0", "1"]

    output = tmp_path / "out"
    analyzed = run_tool(
        "analyze.py", "--trace-dir", str(source), "--output-dir", str(output)
    )
    assert analyzed.returncode == 0, analyzed.stderr
    report = json.loads((output / "batch/report.json").read_text(encoding="utf-8"))
    assert report["summary"]["total_input_tokens"] == 9007199254740995
    assert report["summary"]["total_output_tokens"] == 1
    assert report["summary"]["total_tokens"] == 9007199254740996
    trials = report["tasks"][0]["trials"]
    assert [trial["input_tokens"] for trial in trials] == [9007199254740993, 2]
    assert all(type(trial["input_tokens"]) is int for trial in trials)


def test_parse_batch_float_preserves_whole_numbers_and_marks_rounding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "exact_batch_formatting", SCRIPTS / "report_formatting.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.parse_batch_float("9007199254740993.0") == 9007199254740993
    assert type(module.parse_batch_float("8.0")) is int
    assert module.parse_batch_float("1.25") == 1.25
    rounded = module.parse_batch_float("8.0000000000000001")
    assert isinstance(rounded, float) and rounded.token == "8.0000000000000001"
