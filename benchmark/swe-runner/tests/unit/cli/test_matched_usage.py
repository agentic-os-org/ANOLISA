# SPDX-License-Identifier: Apache-2.0
"""Check common-case model budgets through the public command."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app


def _trace(root: Path, case: str, model: str, tokens: object, output: object = 0, steps: object = 1) -> None:
    directory = root / case
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"trace{len(list(directory.iterdir()))}.json"
    row = dict(model=model, total_input_tokens=tokens, total_output_tokens=output, total_steps=steps)
    path.write_text(json.dumps(row), encoding="utf-8")


def _args(root: Path, *models: str) -> list[str]:
    return ["matched-usage", "--trace-root", str(root), *(word for model in models for word in ("--model", model))]


def test_retries_do_not_change_the_weight_of_a_case(tmp_path: Path) -> None:
    for case, a, b in [("small", [110] * 9, [100]), ("large", [1100], [1000] * 9)]:
        for model, samples in [("A", a), ("B", b)]:
            for tokens in samples:
                _trace(tmp_path, case, model, tokens - 10, 10)
    _trace(tmp_path, "extra", "A", 9000)
    _trace(tmp_path, "large", "unselected", 1)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = CliRunner().invoke(app, _args(tmp_path, "A", "B"))
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["coverage"] == {"A": {"cases": 3, "executions": 11}, "B": {"cases": 2, "executions": 10}}
    assert report["common_cases"] == 2
    assert report["metrics"]["total_tokens"] == {"cases": 2, "means": {"A": "605.00", "B": "550.00"}}
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_match_each_metric_and_pair_tokens_within_executions(tmp_path: Path) -> None:
    _trace(tmp_path, "one", "A", 12, -1, 3)
    _trace(tmp_path, "one", "A", -1, 8, 5)
    _trace(tmp_path, "one", "B", 6, 6, 7)
    _trace(tmp_path, "two", "A", 8, 10, "bad")
    _trace(tmp_path, "two", "B", 2, 4, 99)
    result = CliRunner().invoke(app, _args(tmp_path, "B", "A"))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["metrics"] == {
        "input_tokens": {"cases": 2, "means": {"A": "10.00", "B": "4.00"}},
        "output_tokens": {"cases": 2, "means": {"A": "9.00", "B": "5.00"}},
        "total_tokens": {"cases": 1, "means": {"A": "18.00", "B": "6.00"}},
        "steps": {"cases": 1, "means": {"A": "4.00", "B": "7.00"}},
    }


def test_all_requested_models_must_have_evidence(tmp_path: Path) -> None:
    for label in ("A", "B", "C"):
        _trace(tmp_path, "shared", label, -1 if label == "C" else 0, 0)
    _trace(tmp_path, "partial", "A", 100)
    _trace(tmp_path, "partial", "B", 200)
    result = CliRunner().invoke(app, _args(tmp_path, "A", "B", "C"))
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["common_cases"] == 1
    assert report["metrics"]["total_tokens"] == {"cases": 0, "means": {"A": None, "B": None, "C": None}}
    assert report["metrics"]["output_tokens"] == {"cases": 1, "means": {"A": "0.00", "B": "0.00", "C": "0.00"}}


def test_round_after_averaging_cases(tmp_path: Path) -> None:
    for tokens in (0, 0, 1):
        _trace(tmp_path, "x", "A", tokens)
    _trace(tmp_path, "y", "A", 0)
    for case in ("x", "y"):
        _trace(tmp_path, case, "B", 2**53 + 1)
    result = CliRunner().invoke(app, _args(tmp_path, "A", "B"))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["metrics"]["input_tokens"]["means"] == {"A": "0.17", "B": "9007199254740993.00"}


@pytest.mark.parametrize("models", [("A",), ("A", "A"), ("A", " "), ("A", "missing"), ("A", "B")])
def test_unusable_comparisons_fail_without_json(tmp_path: Path, models: tuple[str, ...]) -> None:
    _trace(tmp_path, "x", "A", 1)
    _trace(tmp_path, "y", "B", 2)
    result = CliRunner().invoke(app, _args(tmp_path, *models))
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Error" in result.stderr


def test_broken_trace_cannot_publish_partial_results(tmp_path: Path) -> None:
    for model in ("A", "B"):
        _trace(tmp_path, "x", model, 1)
    (tmp_path / "x" / "trace_bad.json").write_text("{", encoding="utf-8")
    result = CliRunner().invoke(app, _args(tmp_path, "A", "B"))
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "trace_bad.json" in result.stderr
