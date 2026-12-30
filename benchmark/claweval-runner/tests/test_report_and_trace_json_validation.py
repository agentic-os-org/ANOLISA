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

"""Regression tests for non-finite JSON constants in ClawEval readers."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import compare_batch_results as comparison  # noqa: E402
import summarize_results  # noqa: E402
from ce_runner import session_order  # noqa: E402
from ce_runner.grader_paths import load_env_snapshot_file  # noqa: E402
from ce_runner.trace_json import parse_trace_event  # noqa: E402

CONSTANTS = ["NaN", "Infinity", "-Infinity"]


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _batch(task_id: str, **overrides) -> str:
    record = {
        "task_id": task_id,
        "avg_passed": True,
        "avg_score": 1.0,
        "error": None,
        "trials": [{"error": None}],
    }
    record.update(overrides)
    return json.dumps([record])


def test_blank_error_markers_are_not_errors(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "batch.json",
        _batch("t1", error="   ", trials=[{"error": "  "}, {"error": None}]),
    )
    outcome = comparison.load_batch(path)["t1"]
    assert outcome.status == "pass"
    assert outcome.error_trials == 0


def test_non_blank_error_markers_still_mark_errors(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "batch.json",
        _batch("t1", error="judge failed", trials=[{"error": "boom"}]),
    )
    outcome = comparison.load_batch(path)["t1"]
    assert outcome.status == "error"
    assert outcome.error_trials == 1


@pytest.mark.parametrize("constant", CONSTANTS)
def test_comparison_rejects_non_finite_json_constants(tmp_path: Path, constant: str) -> None:
    text = (
        '[{"task_id": "t1", "avg_passed": true, "avg_score": 1.0, '
        f'"error": null, "trials": [{{"wall_time_s": {constant}}}]}}]'
    )
    path = _write(tmp_path, "batch.json", text)
    with pytest.raises(comparison.BatchComparisonError, match="non-finite JSON number"):
        comparison.load_batch(path)


@pytest.mark.parametrize("constant", CONSTANTS)
def test_summary_rejects_non_finite_batch_scores(tmp_path: Path, constant: str) -> None:
    text = (
        '[{"task_id": "t1", "avg_passed": true, "avg_score": 1.0, '
        f'"trials": [{{"task_score": {constant}}}]}}]'
    )
    path = _write(tmp_path, "batch.json", text)
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        summarize_results.load_data(path)


def test_summary_skips_report_with_non_finite_constant(tmp_path: Path) -> None:
    report_dir = tmp_path / "reports"
    report_dir.mkdir()
    _write(
        report_dir,
        "bad.json",
        '{"trace_file": "M001.jsonl", "category": "other", "key_reason_zh": NaN}',
    )
    _write(
        report_dir,
        "good.json",
        '{"trace_file": "M002.jsonl", "category": "other", "key_reason_zh": "x"}',
    )
    sources: list[Path] = []
    reports = summarize_results.load_reports(str(report_dir), sources=sources)
    assert "M002.jsonl" in reports
    assert [path.name for path in sources] == ["good.json"]


@pytest.mark.parametrize("constant", CONSTANTS)
def test_trace_reader_rejects_non_finite_json_constants(constant: str) -> None:
    line = f'{{"type": "trace_start", "trace_id": "t1", "score": {constant}}}\n'.encode()
    assert parse_trace_event(line) is None


def test_trace_reader_keeps_valid_events_and_drops_bom() -> None:
    plain = b'{"type": "trace_start", "trace_id": "t1"}\n'
    bom = b"\xef\xbb\xbf" + plain
    assert parse_trace_event(plain) == {"type": "trace_start", "trace_id": "t1"}
    assert parse_trace_event(bom) == {"type": "trace_start", "trace_id": "t1"}
    assert parse_trace_event(b"[1, 2]\n") is None


@pytest.mark.parametrize("constant", CONSTANTS)
def test_session_event_decoder_rejects_non_finite_json_constants(constant: str) -> None:
    line = f'{{"type": "message", "score": {constant}}}'
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        session_order.decode_event(line, 1)
    with pytest.raises(session_order.InvalidHistory):
        session_order.decode_session_event(line, 1)


@pytest.mark.parametrize("constant", CONSTANTS)
def test_env_snapshot_loader_rejects_non_finite_json_constants(
    tmp_path: Path, constant: str
) -> None:
    path = _write(tmp_path, "snapshot.json", f'{{"timeout": {constant}}}')
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        load_env_snapshot_file(path)
