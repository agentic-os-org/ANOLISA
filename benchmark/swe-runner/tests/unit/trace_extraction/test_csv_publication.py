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
import os
from pathlib import Path

import pytest

from swe_runner.trace_extraction import analysis
from swe_runner.trace_extraction.export import write_trace_analysis_csvs
from swe_runner.trace_extraction.helpers import ExtractionError


def _trace(root: Path, case: str, **fields: object) -> None:
    path = root / case / "trace.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"session_id": case, **fields}), encoding="utf-8")


def _files(output: Path) -> dict[Path, bytes]:
    return {path.relative_to(output): path.read_bytes() for path in output.rglob("*") if path.is_file()}


@pytest.mark.parametrize("folder", ["trace_details", "trace_metrics"])
def test_export_keeps_linked_report_intact(tmp_path: Path, folder: str) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    first, second = tmp_path / "first", tmp_path / "second"
    _trace(old, "original", total_input_tokens=3)
    _trace(new, "replacement", total_input_tokens=7)
    write_trace_analysis_csvs(old, first)
    original = _files(first)
    second.mkdir()
    try:
        (second / folder).symlink_to(first / folder, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks unavailable")

    with pytest.raises(ExtractionError, match=folder):
        write_trace_analysis_csvs(new, second)
    assert _files(first) == original
    if folder == "trace_details":
        assert not (second / "trace_metrics").exists()
    assert not (second / "trace_summary.csv").exists()

    # A link to the entire report shares the same publication lock.
    alias = tmp_path / "alias"
    alias.symlink_to(first, target_is_directory=True)
    write_trace_analysis_csvs(new, alias)
    assert (first / "trace_details/replacement.csv").is_file()
    assert b"replacement" in (first / "trace_metrics/trace_metrics.csv").read_bytes()


@pytest.mark.parametrize("key", ["[/bold]", "[red]count[/red]", ":rocket:"])
def test_cli_reports_literal_duplicate_key_and_keeps_csvs(tmp_path: Path, key: str) -> None:
    from typer.testing import CliRunner

    from swe_runner.cli import app

    root, output = tmp_path / "traces", tmp_path / "out"
    _trace(root, "case", total_input_tokens=5)
    reports = output / "analyze-traces"
    write_trace_analysis_csvs(root, reports)
    original = {path: path.read_bytes() for path in reports.rglob("*.csv")}
    assert reports / "trace_summary.csv" in original

    path = root / "case" / "trace.json"
    path.write_text(f'{{"{key}": 1, "{key}": 2}}', encoding="utf-8")
    result = CliRunner().invoke(app, ["analyze-traces", "--trace-root", str(root), "--output", str(output)])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    message = result.output.replace("\n", "")
    assert str(path) in message
    assert f"duplicate trace field {key!r}" in message
    assert {path: path.read_bytes() for path in reports.rglob("*.csv")} == original


@pytest.mark.parametrize("stage", ["trace", "summary"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_counters_preserve_previous_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, value: float
) -> None:
    root, output = tmp_path / "traces", tmp_path / "out"
    _trace(root, "case", tool_call_counts={"exec": 1})
    write_trace_analysis_csvs(root, output)
    original = _files(output)

    # Inject after parsing or integer filtering so each JSON writer sees the bad count.
    if stage == "trace":
        monkeypatch.setattr(analysis, "_read_trace_object", lambda _: {"tool_call_counts": {"exec": value}})
    else:
        monkeypatch.setattr(analysis, "_counter_from_mapping", lambda _: {"exec": value})

    with pytest.raises(ValueError, match="Out of range float"):
        write_trace_analysis_csvs(root, output)
    assert _files(output) == original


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


def test_concurrent_publication_cannot_mix_two_exports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, output = tmp_path / "traces", tmp_path / "out"
    _trace(root, "first")
    _trace(root, "second")
    first = [root / "first/trace.json"]
    second = [root / "second/trace.json"]
    replace = Path.replace
    attempts = []

    def try_second_export(path: Path, target: Path) -> Path:
        if target == output / "trace_details/first.csv":
            try:
                write_trace_analysis_csvs(root, output, trace_files=second)
            except ExtractionError as exc:
                attempts.append(str(exc))
            else:
                attempts.append("published")
        return replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", try_second_export)
        details, summary = write_trace_analysis_csvs(root, output, trace_files=first)

    assert [path.name for path in details.iterdir()] == ["first.csv"]
    assert b"first" in summary.read_bytes()
    assert len(attempts) == 1 and "already being published" in attempts[0]
    assert not list(output.glob(".trace-csv-*"))
    write_trace_analysis_csvs(root, output, trace_files=second)
    assert [path.name for path in details.iterdir()] == ["second.csv"]
    assert b"second" in summary.read_bytes()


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


@pytest.mark.parametrize("blocked", [".", "z-case"])
def test_incomplete_scan_preserves_previous_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: str
) -> None:
    root, output = tmp_path / "traces", tmp_path / "out"
    _trace(root, "a-case", total_input_tokens=5)
    _trace(root, "z-case", total_input_tokens=7)
    write_trace_analysis_csvs(root, output)
    original = _files(output)
    _trace(root, "a-case", total_input_tokens=99)
    denied = root / blocked
    scandir, listdir = os.scandir, os.listdir

    # Simulate the OS refusing to list a directory. pathlib uses different
    # calls for iterdir and glob depending on the Python version.
    def checked_scandir(path):
        if path == denied or path == str(denied):
            raise PermissionError("scan denied")
        return scandir(path)

    def checked_listdir(path):
        if path == denied or path == str(denied):
            raise PermissionError("scan denied")
        return listdir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", checked_scandir)
        patch.setattr(os, "listdir", checked_listdir)
        with pytest.raises(ExtractionError, match="scan denied") as error:
            write_trace_analysis_csvs(root, output)
        assert str(denied) in str(error.value)
    assert _files(output) == original

    write_trace_analysis_csvs(root, output)
    assert b"99" in (output / "trace_details/a-case.csv").read_bytes()
    assert (output / "trace_details/z-case.csv").is_file()


def test_offline_scan_rejects_an_uninspectable_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, output = tmp_path / "traces", tmp_path / "out"
    _trace(root, "case")
    stat = Path.stat

    def unavailable(path: Path, **kwargs: bool) -> os.stat_result:
        if path == root / "case":
            raise PermissionError("cannot inspect case")
        return stat(path, **kwargs)

    monkeypatch.setattr(Path, "stat", unavailable)
    with pytest.raises(ExtractionError, match="cannot inspect case"):
        write_trace_analysis_csvs(root, output)
    assert not output.exists()


def test_offline_scan_ignores_non_traces_and_empty_directories(tmp_path: Path) -> None:
    root, output = tmp_path / "traces", tmp_path / "out"
    _trace(root, "case")
    (root / "empty").mkdir()
    for path in (root / "trace.json", root / "case/notrace.json", root / "case/trace.json.tmp"):
        path.write_text("not JSON", encoding="utf-8")
    details, _ = write_trace_analysis_csvs(root, output)
    assert [path.name for path in details.iterdir()] == ["case.csv"]
