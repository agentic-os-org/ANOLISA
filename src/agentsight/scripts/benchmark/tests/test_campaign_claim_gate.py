"""Incomplete campaigns retain measurements without authorizing optimization claims."""

import copy
import json
from pathlib import Path

import pytest
from test_benchmark import aggregate_report, campaign_data, complete_summary
from test_campaign_matrix_evidence import complete_formal_evidence


def write_report(
    tmp_path: Path, manifest: dict, *, configured: str | None = None, missing: str | None = None
) -> tuple[dict, str]:
    configuration = campaign_data(tmp_path)
    if configured is not None:
        configuration["comparison_mode"] = configured
    settings, items, capacities, recovery, faults, regression = complete_formal_evidence(1)
    for section, values in settings.items():
        configuration[section].update(values)
    for _, run in items:
        run["summary"] = complete_summary(run.get("qps", 100))
        if run["version"] == "optimized":
            run["summary"]["resources"]["cpu_pct"]["avg"] = 10
    if missing == "regression":
        regression["full"] = False
    elif missing == "matrix":
        items[0][1]["evaluation"]["verdict"] = "FAIL"
    elif missing == "recovery":
        recovery.clear()
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    original = copy.deepcopy(items)
    result = aggregate_report.write_final(
        tmp_path,
        configuration,
        aggregate_report.matrix_rows(items),
        capacities,
        items,
        recovery,
        faults,
        regression,
    )
    assert items == original
    assert result == json.loads((tmp_path / "final-summary.json").read_text())
    assert result["comparison"]["metrics"]["cpu_avg_pct"]["delta_pct"] == -50
    return result, (tmp_path / "final-report.md").read_text()


@pytest.mark.parametrize("mode", ["ab_comparison", "aa_calibration"])
@pytest.mark.parametrize("missing", [None, "regression", "matrix", "recovery"])
def test_claim_permission_requires_complete_evidence(
    tmp_path: Path, mode: str, missing: str | None
) -> None:
    result, document = write_report(
        tmp_path, {"frozen": {"comparison_mode": mode}}, missing=missing
    )
    allowed = missing is None and mode == "ab_comparison"
    assert result["optimization_claim_allowed"] is allowed
    assert result["verdict"] == ("PASS" if missing is None else "INCONCLUSIVE")
    assert ("CPU 占用降低" in document) is allowed


@pytest.mark.parametrize(
    "configured, manifest, expected",
    [
        ("aa_calibration", {}, "aa_calibration"),
        ("aa_calibration", {"frozen": {}}, "aa_calibration"),
        ("ab_comparison", {"frozen": {"comparison_mode": "aa_calibration"}}, "aa_calibration"),
        (None, {}, "ab_comparison"),
    ],
)
def test_calibration_from_config_or_runner_override(
    tmp_path: Path, configured: str | None, manifest: dict, expected: str
) -> None:
    result, document = write_report(tmp_path, manifest, configured=configured)
    assert result["comparison_mode"] == expected
    assert result["verdict"] == "PASS"
    assert result["optimization_claim_allowed"] is (expected == "ab_comparison")
    assert ("A/A 测量波动" in document) is (expected == "aa_calibration")
    assert ("CPU 占用降低" in document) is (expected == "ab_comparison")


@pytest.mark.parametrize(
    "configured, frozen",
    [
        ("aa_calibration", {"comparison_mode": "ab_comparison"}),
        ("ab_comparison", {"comparison_mode": "invalid"}),
        ("ab_comparison", {"comparison_mode": None}),
        ("ab_comparison", {"comparison_mode": ["ab_comparison"]}),
        ("aa_calibration", None),
    ],
)
def test_invalid_mode_evidence_blocks_claims(
    tmp_path: Path, configured: str, frozen: object
) -> None:
    result, document = write_report(tmp_path, {"frozen": frozen}, configured=configured)
    assert result["comparison_mode"] == configured
    assert result["verdict"] == "INCONCLUSIVE"
    assert result["optimization_claim_allowed"] is False
    assert any("frozen" in issue for issue in result["issues"])
    assert "INCONCLUSIVE" in document
    assert "CPU 占用降低" not in document
