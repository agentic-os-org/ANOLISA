# SPDX-License-Identifier: Apache-2.0
"""Summaries retain Unicode with locale decoding and ASCII stdout enabled."""

import csv
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/summarize_results.py"
TITLE = "邮件 € 😀"


def batch_file(path: Path, title: str = TITLE, escaped: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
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
    return path


def run_summary(*arguments: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, arguments)],
        env={
            **os.environ,
            "PYTHONUTF8": "0",
            "PYTHONCOERCECLOCALE": "0",
            "PYTHONIOENCODING": "ascii",
            "LC_ALL": "C",
        },
        capture_output=True,
        check=False,
        timeout=20,
    )


@pytest.mark.parametrize(
    ("field", "value", "format_name"),
    [
        ("input_tokens", True, "csv"),
        ("output_tokens", -4, "table"),
        ("input_tokens", 1.25, "table"),
        ("wall_time_s", -0.5, "csv"),
    ],
)
def test_bad_usage_keeps_previous_summary(tmp_path, field, value, format_name):
    source = tmp_path / "batch_results.json"
    output = tmp_path / "summary"
    trials = [{"input_tokens": 5}, {field: value}]
    source.write_text(json.dumps([{"task_id": "A", "trials": trials}]), encoding="utf-8")
    output.write_bytes(b"prior")

    result = run_summary("--input", source, "--format", format_name, "--output", output)

    assert result.returncode == 1
    assert f"task[0].trials[1].{field}".encode() in result.stderr
    assert b"Traceback" not in result.stderr
    assert not result.stdout
    assert output.read_bytes() == b"prior"


@pytest.mark.parametrize("format_name", ["csv", "table"])
def test_summary_checks_token_digits_before_replacing_output(
    tmp_path: Path, format_name: str
) -> None:
    source = tmp_path / "batch_results.json"
    output = tmp_path / "summary"
    args = ("--input", str(source), "--format", format_name, "--output", str(output))
    batch = '[{"task_id":"T","trials":[{"input_tokens":9007199254740993.0,"output_tokens":8e0}]}]'
    source.write_text(batch, encoding="utf-8-sig")
    result = run_summary(*args)
    assert result.returncode == 0, result.stderr
    before = output.read_bytes()
    assert b"9007199254740993" in before
    source.write_text(batch.replace("8e0", "7.9999999999999999"), encoding="utf-8")
    result = run_summary(*args)
    assert result.returncode == 1
    assert b"task[0].trials[0].output_tokens" in result.stderr
    assert b"Traceback" not in result.stderr
    assert output.read_bytes() == before


def test_summary_keeps_unknown_usage_distinct_from_zero(tmp_path):
    source = tmp_path / "batch_results.json"
    trials = [{"input_tokens": 8.0, "output_tokens": None}, {"output_tokens": 0}]
    source.write_text(json.dumps([{"task_id": "A", "trials": trials}]), encoding="utf-8")
    result = run_summary("--input", source, "--format", "csv")
    assert result.returncode == 0, result.stderr
    rows = csv.DictReader(io.StringIO(result.stdout.decode("utf-8")))
    assert [(r["Input Toks"], r["Output Toks"]) for r in rows] == [("8", "N/A"), ("N/A", "0")]


@pytest.mark.parametrize("format_name", ["csv", "table"])
@pytest.mark.parametrize("to_file", [False, True])
def test_unicode_output_does_not_depend_on_locale(
    tmp_path: Path,
    format_name: str,
    to_file: bool,
) -> None:
    source = batch_file(tmp_path / "input.json")
    original = source.read_bytes()
    destination = tmp_path / "报告_😀.txt"
    arguments = ["--input", str(source), "--format", format_name]
    if to_file:
        arguments += ["--output", str(destination)]
    result = run_summary(*arguments)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    if to_file:
        assert result.stdout.decode("utf-8").splitlines() == [
            f"Written to {destination}"
        ]
    text = (destination.read_bytes() if to_file else result.stdout).decode("utf-8")
    assert TITLE in text
    if format_name == "csv":
        assert list(csv.reader(io.StringIO(text)))[1][1] == TITLE
    assert source.read_bytes() == original


def test_raw_utf8_batch_is_decoded_as_utf8(tmp_path: Path) -> None:
    source = batch_file(tmp_path / "input.json", escaped=False)
    result = run_summary("--input", str(source), "--format", "csv")
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert list(csv.reader(io.StringIO(result.stdout.decode("utf-8"))))[1][1] == TITLE


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_raw_utf8_reports_retain_failure_text(tmp_path: Path, encoding: str) -> None:
    source = batch_file(tmp_path / "input.json", title="ASCII control")
    reports = tmp_path / "reports"
    reports.mkdir()
    report = reports / "T001_abc.json"
    report.write_text(
        json.dumps(
            {
                "trace_file": "T001_abc.jsonl",
                "status": "fail",
                "failure_classification": {
                    "category": "tool_error",
                    "key_reason_zh": TITLE,
                },
            },
            ensure_ascii=False,
        ),
        encoding=encoding,
    )
    original = report.read_bytes()
    result = run_summary(
        "--input", str(source), "--report-dir", str(reports), "--format", "csv"
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    rows = list(csv.reader(io.StringIO(result.stdout.decode("utf-8"))))
    assert rows[1][-1] == f"tool_error | {TITLE}"
    assert report.read_bytes() == original


def test_utf8_config_can_select_a_unicode_trace_directory(tmp_path: Path) -> None:
    config = tmp_path / "claw-eval/config.yaml"
    config.parent.mkdir()
    folder = "traces_目录_€_😀"
    config.write_text(f'defaults:\n  trace_dir: "{folder}"\n', encoding="utf-8")
    batch_file(tmp_path / folder / "run/batch_results.json", title="Unrelated batch")
    batch_file(
        config.parent / folder / "run/batch_results.json", title="Config control"
    )
    result = run_summary("--config", str(config), "--format", "csv")
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    rows = list(csv.reader(io.StringIO(result.stdout.decode("utf-8"))))
    assert rows[1][1] == "Config control"


def test_unicode_config_still_protects_batch_from_output(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("defaults:\n  trace_dir: 运行\n", encoding="utf-8")
    source = batch_file(tmp_path / "运行" / "batch_results.json")
    original = source.read_bytes()

    result = run_summary("--config", str(config), "--output", str(source))

    assert result.returncode == 2
    assert b"--output would overwrite input file" in result.stderr
    assert source.read_bytes() == original


def test_ascii_csv_and_newlines_are_unchanged(tmp_path: Path) -> None:
    source = batch_file(tmp_path / "input.json", title="ASCII control")
    output = tmp_path / "output.csv"
    result = run_summary(
        "--input", str(source), "--format", "csv", "--output", str(output)
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    rows = list(csv.reader(io.StringIO(output.read_bytes().decode("utf-8"))))
    assert len(rows) == 2
    assert rows[1][1] == "ASCII control"
    assert b"\r\r\n" not in output.read_bytes()
