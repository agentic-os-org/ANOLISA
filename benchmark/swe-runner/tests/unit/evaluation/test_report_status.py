# SPDX-License-Identifier: Apache-2.0
"""Check the public text renderer against the structured evaluation results."""

import pytest

from swe_runner.evaluation import EvalInstanceResult, EvalReport, generate_report_text


@pytest.mark.parametrize("status", ["RESOLVED_FULL", "RESOLVED_PARTIAL", "RESOLVED_NO"])
def test_report_preserves_resolution_status(status: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "120")
    full = status == "RESOLVED_FULL"
    report = EvalReport(
        total_instances=1,
        resolved_full=int(full),
        resolved_partial=int(status == "RESOLVED_PARTIAL"),
        resolved_no=int(status == "RESOLVED_NO"),
        patch_failed=0,
        error_count=0,
        resolution_rate=float(full),
        instance_results=[
            EvalInstanceResult(
                instance_id="django__django-1",
                resolved=full,
                resolution_status=status,
                patch_applied=True,
            )
        ],
        run_id="example",
        dataset_name="SWE-bench/SWE-bench_Lite",
        evaluated_at="2026-01-01T00:00:00+00:00",
    )

    row = next(line for line in generate_report_text(report).splitlines() if "django__django-1" in line)
    assert status in row


def test_report_keeps_parameterized_instance_ids_distinct(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "120")
    report = EvalReport(
        total_instances=2,
        resolved_full=1,
        resolved_partial=0,
        resolved_no=1,
        patch_failed=0,
        error_count=0,
        resolution_rate=0.5,
        instance_results=[
            EvalInstanceResult(
                instance_id="orm__query-42[sqlite]",
                resolved=True,
                resolution_status="RESOLVED_FULL",
                patch_applied=True,
            ),
            EvalInstanceResult(
                instance_id="orm__query-42[postgres]",
                resolved=False,
                resolution_status="RESOLVED_NO",
                patch_applied=True,
            ),
        ],
        run_id="example",
        dataset_name="example/orm-bench",
        evaluated_at="2026-01-01T00:00:00+00:00",
    )

    rows = [line for line in generate_report_text(report).splitlines() if "orm__query-42" in line]
    assert len(rows) == 2
    assert "orm__query-42[sqlite]" in rows[0]
    assert "RESOLVED_FULL" in rows[0]
    assert "orm__query-42[postgres]" in rows[1]
    assert "RESOLVED_NO" in rows[1]
