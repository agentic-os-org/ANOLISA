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

import json
from pathlib import Path

import pytest

from swe_runner.trace_extraction.export import write_trace_analysis_csvs
from swe_runner.trace_extraction.helpers import ExtractionError


def _trace(root: Path, case: str, **fields: object) -> None:
    path = root / case / "trace.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"session_id": case, **fields}), encoding="utf-8")


def _files(output: Path) -> dict[Path, bytes]:
    return {path.relative_to(output): path.read_bytes() for path in output.rglob("*") if path.is_file()}


@pytest.mark.parametrize("field", ["model", "tool_call_counts"])
def test_failed_csv_encoding_keeps_the_previous_export(tmp_path: Path, field: str) -> None:
    root, output = tmp_path / "traces", tmp_path / "out"
    _trace(root, "original", total_input_tokens=5)
    write_trace_analysis_csvs(root, output)
    original = _files(output)
    # A JSON escape can survive parsing but fail UTF-8 output. Counters are
    # written only in the metrics file, after every detail and the summary.
    value = "cut-\ud800"
    _trace(root, "new", **{field: value if field == "model" else {value: 1}})
    with pytest.raises(ExtractionError, match="CSV"):
        write_trace_analysis_csvs(root, output, trace_files=[root / "new/trace.json"])
    assert _files(output) == original
    assert not list(output.glob(".trace-csv-*"))


def test_failed_publication_rolls_back_replacements_and_stale_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, output = tmp_path / "traces", tmp_path / "out"
    _trace(root, "old")
    _trace(root, "same", total_input_tokens=5)
    details, summary = write_trace_analysis_csvs(root, output)
    (details / "notes.txt").write_bytes(b"not a report")
    original = _files(output)
    _trace(root, "new")
    _trace(root, "same", total_input_tokens=99)
    selected = [root / "new/trace.json", root / "same/trace.json"]
    replace = Path.replace
    failed = False

    def fail_once(path: Path, target: Path) -> Path:
        nonlocal failed
        if target == summary and not failed:
            failed = True
            raise PermissionError("report is busy")
        return replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_once)
        with pytest.raises(ExtractionError, match="report is busy"):
            write_trace_analysis_csvs(root, output, trace_files=selected)
    assert failed
    assert _files(output) == original
    assert not list(output.glob(".trace-csv-*"))

    assert write_trace_analysis_csvs(root, output, trace_files=selected) == (details, summary)
    assert sorted(p.name for p in details.iterdir()) == ["new.csv", "notes.txt", "same.csv"]
    assert (details / "notes.txt").read_bytes() == b"not a report"
    assert b"99" in (details / "same.csv").read_bytes()
    assert b"old" not in summary.read_bytes()
    assert b"new" in (output / "trace_metrics/trace_metrics.csv").read_bytes()


def test_invalid_metrics_destination_preserves_prior_csvs_and_other_files(tmp_path: Path) -> None:
    root, output = tmp_path / "traces", tmp_path / "out"
    _trace(root, "original")
    write_trace_analysis_csvs(root, output)
    metrics = output / "trace_metrics/trace_metrics.csv"
    metrics.rename(metrics.with_suffix(".saved"))
    metrics.mkdir()
    (metrics / "keep").write_bytes(b"not a CSV file")
    original = _files(output)
    _trace(root, "new")
    with pytest.raises(ExtractionError, match="trace_metrics.csv"):
        write_trace_analysis_csvs(root, output)
    assert _files(output) == original
    assert not list(output.glob(".trace-csv-*"))


def test_failed_restore_leaves_original_summary_for_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, output = tmp_path / "traces", tmp_path / "out"
    _trace(root, "case", total_input_tokens=5)
    _, summary = write_trace_analysis_csvs(root, output)
    original = _files(output)
    _trace(root, "case", total_input_tokens=99)
    replace = Path.replace

    def block_summary(path: Path, target: Path) -> Path:
        if target == summary:
            raise PermissionError("cannot install or restore summary")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", block_summary)
    with pytest.raises(ExtractionError):
        write_trace_analysis_csvs(root, output)
    (saved,) = output.glob(".trace-csv-backup-*/trace_summary.csv")
    assert saved.read_bytes() == original.pop(Path("trace_summary.csv"))
    for path, content in original.items():
        assert (output / path).read_bytes() == content
