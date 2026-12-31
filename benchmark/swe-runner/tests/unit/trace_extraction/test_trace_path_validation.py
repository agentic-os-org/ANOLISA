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

"""Path validation regression tests for direct trace_extraction APIs."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.trace_extraction import (
    ExtractionError,
    TraceCollectionPlan,
    analyze_trace_files,
    record_openclaw_jsonl_traces_in_window,
    write_trace_analysis_csvs,
)
from swe_runner.trace_extraction.helpers import resolve_trace_io_path
from swe_runner.trace_extraction.recording import OpenClawJsonlTraceRecorder, _write_trace_file


def _set_home(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    for key in ("HOME", "USERPROFILE", "HOMEPATH"):
        monkeypatch.delenv(key, raising=False) if value is None else monkeypatch.setenv(key, value)


def _write_trace(trace_root: Path, case_id: str = "case-1") -> Path:
    path = trace_root / case_id / "trace1.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"session_id": "s1", "total_input_tokens": 10, "total_output_tokens": 5}), encoding="utf-8")
    return path


@pytest.mark.parametrize("bad_path", ["", "   ", "a\x00b", "a\nb", "a\x7fb", "a\u0085b"])
def test_resolve_trace_io_path_rejects_blank_and_control_chars(bad_path: str) -> None:
    with pytest.raises(ExtractionError, match="Invalid trace_root"):
        resolve_trace_io_path(bad_path, label="trace_root", expect_dir=True)


def test_resolve_trace_io_path_spaces_tilde_and_dot_tilde(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home(monkeypatch, str(tmp_path / "home"))
    assert resolve_trace_io_path(" traces ", label="trace_root") == Path(" traces ")
    assert resolve_trace_io_path("~/traces ", label="trace_root") == tmp_path / "home" / "traces "
    anchored = resolve_trace_io_path("./~/traces", label="trace_root")
    assert anchored == tmp_path / "~" / "traces" and anchored.expanduser() == anchored
    for blank_home in ("", "   "):
        _set_home(monkeypatch, blank_home)
        with pytest.raises(ExtractionError, match="home directory is unavailable"):
            resolve_trace_io_path("~/traces", label="trace_root", expect_dir=True)


def test_analyze_and_export_validate_paths_before_disk_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    valid = _write_trace(tmp_path / "traces")

    with patch("swe_runner.trace_extraction.analysis._read_trace_object") as mock_read:
        for bad_entry in ("", "bad\u0085.json", tmp_path / "traces"):
            with pytest.raises(ExtractionError, match="Invalid trace_files"):
                analyze_trace_files(tmp_path, trace_files=[valid, bad_entry])
        mock_read.assert_not_called()

    _set_home(monkeypatch, "   ")
    with patch("swe_runner.trace_extraction.export.analyze_trace_files") as mock_analyze:
        for bad_out in ("", "   ", "out\u0085", "~/out", blocker, blocker / "nested"):
            with pytest.raises(ExtractionError, match="Invalid output_dir"):
                write_trace_analysis_csvs(tmp_path / "traces", bad_out)
        mock_analyze.assert_not_called()
    assert not (tmp_path / "trace_summary.csv").exists()

    home = tmp_path / "home"
    _set_home(monkeypatch, str(home))
    _write_trace(home / "traces")
    assert len(analyze_trace_files("~/traces")[0]) == 1
    details_dir, summary_csv = write_trace_analysis_csvs("~/traces", "~/csv-out")
    assert details_dir == home / "csv-out" / "trace_details" and summary_csv.is_file()
    rel_details, rel_summary = write_trace_analysis_csvs(tmp_path / "traces", "./~/rel-out")
    assert rel_details == tmp_path / "~" / "rel-out" / "trace_details" and rel_summary.is_file()


def test_analyze_trace_files_accepts_bom_prefixed_trace_json(tmp_path: Path) -> None:
    trace_root = tmp_path / "traces"
    path = trace_root / "case-1" / "trace1.json"
    path.parent.mkdir(parents=True)
    payload = {"session_id": "s1", "total_input_tokens": 10, "total_output_tokens": 5}
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))

    rows, _summary = analyze_trace_files(trace_root)

    assert len(rows) == 1


def test_recording_and_plan_validate_paths_before_side_effects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    _set_home(monkeypatch, "")

    with patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces") as mock_iter:
        for bad_root in ("", "   ", "dir\u0085", "~/traces", blocker, blocker / "sub"):
            with pytest.raises(ExtractionError, match="Invalid trace_root"):
                record_openclaw_jsonl_traces_in_window(0, 10, trace_root=bad_root)
        mock_iter.assert_not_called()

    home = tmp_path / "home"
    _set_home(monkeypatch, str(home))
    assert _write_trace_file("case-1", "~/recorded", {"session_id": "s1"}) == home / "recorded" / "case-1" / "trace1.json"
    recorder = OpenClawJsonlTraceRecorder(profiles_root=tmp_path)
    with (
        patch("swe_runner.trace_extraction.recording.iter_openclaw_jsonl_traces", return_value=[]),
        pytest.raises(ExtractionError, match="Invalid trace_root"),
    ):
        recorder.record_window(start_ns=0, end_ns=10, trace_root=blocker / "child")

    meta = home / "run" / "run_metadata.json"
    meta.parent.mkdir(parents=True)
    meta.write_text(json.dumps({"started_at_ns": 1, "ended_at_ns": 2, "session_ids": {"c1": "s1"}}), encoding="utf-8")
    with patch("swe_runner.trace_extraction.plan._load_metadata") as mock_load:
        with pytest.raises(ExtractionError, match="Invalid openclaw_profiles_dir"):
            TraceCollectionPlan.resolve(run_metadata_path=meta, openclaw_profiles_dir=blocker / "profiles")
        with pytest.raises(ExtractionError, match="Invalid run_metadata_path"):
            TraceCollectionPlan.resolve(run_metadata_path=tmp_path)
        mock_load.assert_not_called()

    plan = TraceCollectionPlan.resolve(run_metadata_path="~/run/run_metadata.json")
    assert plan.profiles_root == home / "run" / "openclaw-profiles"
    source_plan = MagicMock()
    plan.source_plan = source_plan
    for bad_root in ("", "bad\u0085", blocker, blocker / "traces"):
        with pytest.raises(ExtractionError, match="Invalid trace_root"):
            plan.collect(bad_root)
        with pytest.raises(ExtractionError, match="Invalid trace_root"):
            TraceCollectionPlan.resolve().collect(bad_root)
    source_plan.collect.assert_not_called()
