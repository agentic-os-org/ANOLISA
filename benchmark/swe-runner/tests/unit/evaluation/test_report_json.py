# SPDX-License-Identifier: Apache-2.0
"""Evaluation reports must survive transfer between hosts with different locales."""

import json
from functools import partialmethod
from pathlib import Path

import pytest

from swe_runner.evaluation import EvalReport, save_report_json


@pytest.mark.parametrize("run_id", ["测试", "demo-🚀"])
def test_report_json_round_trips_on_legacy_locale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_id: str) -> None:
    # Simulate a Windows default even on UTF-8 hosts. Explicit encodings take precedence.
    monkeypatch.setattr(Path, "write_text", partialmethod(Path.write_text, encoding="cp936"))
    report = EvalReport(
        total_instances=0,
        resolved_full=0,
        resolved_partial=0,
        resolved_no=0,
        patch_failed=0,
        error_count=0,
        resolution_rate=0,
        instance_results=[],
        run_id=run_id,
        dataset_name="sample",
        evaluated_at="2026-12-21T00:00:00Z",
    )

    path = save_report_json(report, tmp_path)

    assert json.loads(path.read_text(encoding="utf-8")) == report.model_dump(mode="json")


def test_failed_report_write_keeps_last_evaluation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = EvalReport(
        total_instances=0,
        resolved_full=0,
        resolved_partial=0,
        resolved_no=0,
        patch_failed=0,
        error_count=0,
        resolution_rate=0,
        instance_results=[],
        run_id="original",
        dataset_name="sample",
        evaluated_at="2026-12-21T00:00:00Z",
    )
    path = save_report_json(report, tmp_path)
    previous = path.read_bytes()

    def short_write(target: Path, data: str, **kwargs: object) -> None:
        target.write_bytes(data[:10].encode())
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", short_write)
    with pytest.raises(OSError, match="disk full"):
        save_report_json(report.model_copy(update={"run_id": "new"}), tmp_path)
    assert path.read_bytes() == previous
    assert list(tmp_path.iterdir()) == [path]
