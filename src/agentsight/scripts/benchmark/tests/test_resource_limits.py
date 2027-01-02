"""Verify the CI resource gate fails closed and accepts exact limit boundaries."""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SINGLE_RUN = Path(__file__).parents[1] / "single_run"
sys.path.insert(0, str(SINGLE_RUN))
import check_resource_limits
from test_resource_report import artifacts, resource_report


@pytest.fixture
def summary() -> dict[str, Any]:
    return {
        "valid": True,
        "rss_unit": "MiB",
        "cpu_unit": "% of one logical CPU (100% = one logical CPU)",
        "settings": {
            "agents": 32,
            "connection_capacity": 128,
            "payload_kb": 1024,
            "tokens_per_second": 100,
            "tokens_per_response": 1000,
            "duration": 300,
            "ring_buffer_mb": 64,
            "cpu_budget_percent": 25,
            "mode": "cli",
        },
        "runs": {
            "run": {
                "valid": True,
                "measurement_window": {"start": 10, "end": 310},
                "rss_average_mib": 265,
                "rss_peak_mib": 300,
                "cpu_average_pct": 25,
            }
        },
    }


def test_exact_limits_pass(summary: dict[str, Any]) -> None:
    passed, text = check_resource_limits.evaluate(summary)
    assert passed
    assert set(check_resource_limits.LIMITS) == {
        "rss_average_mib",
        "rss_peak_mib",
        "cpu_average_pct",
    }
    assert text.count("| PASS |") == 3
    assert "265 MiB" in text
    assert "25 %" in text
    assert "Result: PASS" in text


@pytest.mark.parametrize(
    ("average", "peak", "expected"),
    [
        (120, 200, True),
        (200, 200, True),
        (0.10000000000000002, 0.1, True),
        (200.000001, 200, False),
        (200, 100, False),
        (265, 264, False),
    ],
)
def test_rss_ordering(
    summary: dict[str, Any], average: float, peak: float, expected: bool
) -> None:
    summary["runs"]["run"].update(rss_average_mib=average, rss_peak_mib=peak)
    passed, text = check_resource_limits.evaluate(summary)
    assert passed is expected
    assert ("Average RSS exceeds peak RSS" in text) is not expected
    assert "exceeds its limit" not in text
    assert f"Result: {'PASS' if expected else 'FAIL'}" in text


@pytest.mark.parametrize("average", [280, 10**400])
def test_rss_over_limit_and_inverted(summary: dict[str, Any], average: int) -> None:
    summary["runs"]["run"].update(rss_average_mib=average, rss_peak_mib=270)
    passed, text = check_resource_limits.evaluate(summary)
    assert not passed
    assert f"Average RSS exceeds its limit: {average} MiB > 265 MiB" in text
    assert f"Average RSS exceeds peak RSS: {average} MiB > 270 MiB" in text


@pytest.mark.parametrize(
    ("metric", "value"),
    [
        ("rss_average_mib", 265.000001),
        ("rss_peak_mib", 300.000001),
        ("cpu_average_pct", 25.000001),
    ],
)
def test_each_limit_fails_without_rounding(
    summary: dict[str, Any], metric: str, value: float
) -> None:
    summary["runs"]["run"][metric] = value
    passed, text = check_resource_limits.evaluate(summary)
    assert not passed
    assert "exceeds its limit" in text
    assert text.count("| FAIL |") == 1


@pytest.mark.parametrize("metric", list(check_resource_limits.LIMITS))
@pytest.mark.parametrize("value", [None, True, False, "0", [], {}, -1, float("nan"), float("inf")])
def test_invalid_metrics_fail(summary: dict[str, Any], metric: str, value: Any) -> None:
    summary["runs"]["run"][metric] = value
    passed, text = check_resource_limits.evaluate(summary)
    assert not passed
    assert text.count(f"Missing or invalid metric: runs.run.{metric}") == 1
    assert "Average RSS exceeds peak RSS" not in text


@pytest.mark.parametrize("metric", list(check_resource_limits.LIMITS))
def test_missing_metrics_fail(summary: dict[str, Any], metric: str) -> None:
    del summary["runs"]["run"][metric]
    passed, text = check_resource_limits.evaluate(summary)
    assert not passed
    assert text.count(f"Missing or invalid metric: runs.run.{metric}") == 1
    assert "Average RSS exceeds peak RSS" not in text


@pytest.mark.parametrize("scope", ["summary", "run"])
@pytest.mark.parametrize("value", [None, False, 1, "true"])
def test_invalid_measurements_fail_even_below_limits(
    summary: dict[str, Any], scope: str, value: Any
) -> None:
    target = summary if scope == "summary" else summary["runs"]["run"]
    target["valid"] = value
    summary["runs"]["run"]["cpu_average_pct"] = 1
    passed, text = check_resource_limits.evaluate(summary)
    assert not passed
    assert "Benchmark is INVALID" in text


@pytest.mark.parametrize("setting", list(check_resource_limits.EXPECTED_SETTINGS))
@pytest.mark.parametrize("replacement", [None, False, "unexpected"])
def test_changed_or_missing_load_settings_fail(
    summary: dict[str, Any], setting: str, replacement: Any
) -> None:
    if replacement is None:
        del summary["settings"][setting]
    else:
        summary["settings"][setting] = replacement
    passed, text = check_resource_limits.evaluate(summary)
    assert not passed
    assert f"Expected settings.{setting}" in text


@pytest.mark.parametrize("unit", ["rss_unit", "cpu_unit"])
def test_incompatible_units_fail(summary: dict[str, Any], unit: str) -> None:
    summary[unit] = "host percent"
    assert not check_resource_limits.evaluate(summary)[0]


@pytest.mark.parametrize("value", [None, [], {}, {"runs": {}}, {"runs": {"run": []}}])
def test_malformed_summary_is_rejected(value: Any) -> None:
    with pytest.raises(ValueError):
        check_resource_limits.evaluate(value)


def test_ab_summary_is_rejected(summary: dict[str, Any]) -> None:
    run = summary["runs"].pop("run")
    summary["runs"] = {"before": run, "after": run}
    with pytest.raises(ValueError, match="exactly one run"):
        check_resource_limits.evaluate(summary)


@pytest.mark.parametrize(
    "window",
    [
        None,
        [],
        {},
        {"start": True, "end": 301},
        {"start": 10, "end": 12},
        {"start": 10, "end": float("inf")},
        {"start": float("nan"), "end": 310},
    ],
)
def test_short_or_invalid_measurement_window_fails(summary: dict[str, Any], window: Any) -> None:
    summary["runs"]["run"]["measurement_window"] = window
    assert not check_resource_limits.evaluate(summary)[0]


def test_generated_resource_report_is_accepted(tmp_path: Path, summary: dict[str, Any]) -> None:
    directory = artifacts(tmp_path, "run", 23, 260)
    (directory / "agents/start.json").write_text(json.dumps({"start": 10, "end": 310}))
    (tmp_path / "settings.json").write_text(json.dumps(summary["settings"]))
    metrics = directory / "metrics.csv"
    with metrics.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    rows[-1].update(monotonic_timestamp="310", cpu_interval_seconds="299")
    with metrics.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    assert resource_report.report(tmp_path, {"run": {}})
    generated = json.loads((tmp_path / "resource-summary.json").read_text())
    assert check_resource_limits.evaluate(generated)[0]


@pytest.mark.parametrize("rss", ["", "nan", "-1"])
def test_missing_rss_evidence_cannot_pass_the_resource_gate(
    tmp_path: Path, summary: dict[str, Any], rss: str
) -> None:
    # Establish a fully valid, below-limit report before corrupting only RSS.
    test_generated_resource_report_is_accepted(tmp_path, summary)
    metrics = tmp_path / "run/metrics.csv"
    with metrics.open(newline="") as handle:
        rows = list(csv.DictReader(handle))
    rows[1]["rss_mb"] = rss
    with metrics.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    assert not resource_report.report(tmp_path, {"run": {}})
    generated = json.loads((tmp_path / "resource-summary.json").read_text())
    assert generated["runs"]["run"]["rss_peak_mib"] == 260
    passed, reason = check_resource_limits.evaluate(generated)
    assert not passed
    assert "Benchmark is INVALID" in reason


@pytest.mark.parametrize("case", ["pass", "inverted", "exceeded", "missing", "malformed", "invalid"])
def test_cli_exit_status_and_job_summary(
    tmp_path: Path, summary: dict[str, Any], case: str
) -> None:
    report = tmp_path / "resource-summary.json"
    job_summary = tmp_path / "job-summary.md"
    job_summary.write_text("Existing summary\n", encoding="utf-8")
    if case == "inverted":
        summary["runs"]["run"].update(rss_average_mib=200, rss_peak_mib=100)
    if case == "exceeded":
        summary["runs"]["run"]["cpu_average_pct"] = 25.1
    if case == "invalid":
        summary["valid"] = False
    if case != "missing":
        report.write_text("{" if case == "malformed" else json.dumps(summary), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SINGLE_RUN / "check_resource_limits.py"),
            "--summary",
            str(report),
        ],
        env={**os.environ, "GITHUB_STEP_SUMMARY": str(job_summary)},
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == (0 if case == "pass" else 1)
    assert "Traceback" not in result.stderr
    assert f"Result: {'PASS' if case == 'pass' else 'FAIL'}" in result.stdout
    assert job_summary.read_text(encoding="utf-8") == "Existing summary\n" + result.stdout
    if case == "inverted":
        assert "Average RSS exceeds peak RSS: 200 MiB > 100 MiB" in result.stdout
