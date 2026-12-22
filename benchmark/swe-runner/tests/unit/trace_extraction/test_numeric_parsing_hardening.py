"""Usage/metric parsing must tolerate bool, NaN and Infinity values.

``json.loads`` accepts the non-standard tokens ``NaN`` / ``Infinity`` and
JSON ``true`` / ``false`` are ``bool`` (a subclass of ``int``). Hand-edited
or third-party trace files containing them previously crashed trace
extraction with ValueError/OverflowError or silently counted ``true`` as 1.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from swe_runner.run.io.run_metadata import _safe_int as metadata_safe_int
from swe_runner.run.io.run_metadata import merge_run_metadata
from swe_runner.trace_extraction import analyze_trace_files
from swe_runner.trace_extraction.helpers import _safe_int
from swe_runner.trace_extraction.openclaw_jsonl import (
    _normalize_usage,
    _usage_float,
    _usage_int,
)


@pytest.mark.parametrize("value", [True, False])
def test_usage_int_ignores_bool(value: bool) -> None:
    assert _usage_int({"input": value}, "input") == 0


def test_usage_int_bool_falls_through_to_next_alias() -> None:
    assert _usage_int({"input": True, "input_tokens": 12}, "input", "input_tokens") == 12


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_usage_int_ignores_non_finite_floats(value: float) -> None:
    assert _usage_int({"input": value}, "input") == 0


def test_usage_int_still_accepts_numbers() -> None:
    assert _usage_int({"input": 7}, "input") == 7
    assert _usage_int({"input": 7.9}, "input") == 7
    assert _usage_int({}, "input") == 0


@pytest.mark.parametrize("value", [True, math.nan, math.inf, -math.inf])
def test_usage_float_rejects_bool_and_non_finite(value: object) -> None:
    assert _usage_float({"cost": value}, "cost") is None


def test_usage_float_accepts_finite_numbers() -> None:
    assert _usage_float({"cost": 0.25}, "cost") == 0.25
    assert _usage_float({"cost": 2}, "cost") == 2.0


def test_normalize_usage_survives_json_nan_tokens() -> None:
    usage = json.loads('{"input": NaN, "output": Infinity, "cost": NaN, "total": 5}')
    normalized = _normalize_usage(usage)
    assert normalized["input_tokens"] == 0
    assert normalized["output_tokens"] == 0
    assert normalized["total_tokens"] == 5
    assert "cost" not in normalized


@pytest.mark.parametrize("value", [True, False, math.nan, math.inf, -math.inf])
def test_trace_safe_int_marks_bool_and_non_finite_invalid(value: object) -> None:
    assert _safe_int(value) is None


def test_trace_safe_int_existing_behavior_preserved() -> None:
    assert _safe_int(None) == 0
    assert _safe_int(3) == 3
    assert _safe_int(3.9) == 3
    assert _safe_int("42") == 42
    assert _safe_int("many") is None


def test_run_metadata_safe_int_ignores_bool() -> None:
    assert metadata_safe_int(True) == 0
    assert metadata_safe_int(5) == 5


def test_merge_run_metadata_does_not_count_bool_as_one() -> None:
    merged = merge_run_metadata(
        {"succeeded": True, "failed": True, "run_count": True},
        {"succeeded": 2, "failed": 0, "run_count": 1},
    )
    assert merged["succeeded"] == 2
    assert merged["failed"] == 0
    assert merged["run_count"] == 1


@pytest.mark.parametrize("invalid", [[], {"count": 12}])
def test_structured_measurements_do_not_bias_trace_statistics(tmp_path: Path, invalid: object) -> None:
    directory = tmp_path / "instance"
    directory.mkdir()
    for idx, value in enumerate((invalid, 30)):
        trace = {
            "total_input_tokens": value,
            "total_output_tokens": 5,
            "total_steps": value,
            "tool_call_count": value,
        }
        (directory / f"trace-{idx}.json").write_text(json.dumps(trace), encoding="utf-8")

    rows, (summary,) = analyze_trace_files(tmp_path, include_metrics=True)
    assert summary["execution_count"] == 2
    assert summary["avg_input_tokens"] == "30.00"
    assert summary["avg_output_tokens"] == "5.00"
    assert summary["trimmed_avg_total_tokens"] == "35.00"
    assert summary["min_total_tokens"] == 35
    assert summary["min_steps"] == 30
    assert summary["avg_tool_call_count"] == "30.00"
    assert rows[0]["total_input_tokens"] == str(invalid)


def test_measured_zero_still_counts_in_trace_statistics(tmp_path: Path) -> None:
    directory = tmp_path / "instance"
    directory.mkdir()
    for idx, value in enumerate((0, 30)):
        (directory / f"trace-{idx}.json").write_text(json.dumps({"total_steps": value}), encoding="utf-8")

    _, (summary,) = analyze_trace_files(tmp_path)
    assert summary["avg_steps"] == "15.00"
    assert summary["min_steps"] == 0
