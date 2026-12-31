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
from swe_runner.trace_extraction.helpers import _safe_int, add_finite_float
from swe_runner.trace_extraction.openclaw_jsonl import (
    _normalize_usage,
    _usage_float,
    _usage_int,
    reconstruct_openclaw_jsonl_session,
)


@pytest.mark.parametrize("value", [True, False])
def test_usage_int_ignores_bool(value: bool) -> None:
    assert _usage_int({"input": value}, "input") == 0


@pytest.mark.parametrize("invalid", [-5, -0.5])
def test_negative_turn_cannot_reduce_session_usage(tmp_path: Path, invalid: float) -> None:
    from swe_runner.trace_extraction.openclaw_jsonl import reconstruct_openclaw_jsonl_session

    path = tmp_path / "session.jsonl"
    turns = [
        {"input": 12, "output": 3, "cacheRead": 4, "totalTokens": 19},
        {
            "input": invalid,
            "prompt_tokens": 8,
            "output": 0,
            "completion_tokens": 7,
            "cacheRead": invalid,
            "totalTokens": invalid,
            "total": 8,
        },
    ]
    path.write_text("".join(json.dumps({"usage": turn}) + "\n" for turn in turns), encoding="utf-8")

    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["total_input_tokens"] == 20
    assert trace["total_output_tokens"] == 3
    assert trace["total_cache_read_tokens"] == 4
    assert trace["total_reported_tokens"] == 27
    assert trace["steps"][1]["input_tokens"] == 8


def test_add_finite_float_returns_none_after_overflow() -> None:
    assert add_finite_float(1e308, 1e308) is None
    assert add_finite_float(None, 1.0) is None
    assert add_finite_float(0.5, 0.25) == 0.75


def test_total_cost_overflow_keeps_steps_and_strict_json(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    lines = [
        {"type": "message", "usage": {"cost": 1e308}, "message": {"role": "assistant", "usage": {}}},
        {"type": "message", "usage": {"estimatedCost": 1e308}, "message": {"role": "assistant", "usage": {}}},
    ]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")

    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["total_cost"] is None
    assert [step["cost"] for step in trace["steps"]] == [1e308, 1e308]
    json.dumps(trace, allow_nan=False)


def test_finite_total_cost_still_accumulates(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    lines = [
        {"type": "message", "usage": {"cost": 0.25}, "message": {"role": "assistant", "usage": {}}},
        {"type": "message", "usage": {"estimatedCost": 0.5}, "message": {"role": "assistant", "usage": {}}},
    ]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")

    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["total_cost"] == 0.75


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


@pytest.mark.parametrize("value", [True, False])
def test_merge_run_metadata_ignores_boolean_outcomes_but_counts_the_run(value: bool) -> None:
    merged = merge_run_metadata(
        {"succeeded": value, "failed": value, "run_count": value},
        {"succeeded": 2, "failed": 0, "run_count": 1},
    )
    assert merged["succeeded"] == 2
    assert merged["failed"] == 0
    # A nonempty record without a valid count still represents one prior run.
    assert merged["run_count"] == 2


@pytest.mark.parametrize(
    ("existing", "expected_runs"),
    [
        ({}, 1),
        ({"run_count": 0}, 2),
        ({"run_count": -1}, 2),
        ({"run_count": 3}, 4),
    ],
)
def test_merge_run_metadata_run_count_fallback(existing: dict[str, int], expected_runs: int) -> None:
    merged = merge_run_metadata(existing, {"run_count": 1})
    assert merged["run_count"] == expected_runs
