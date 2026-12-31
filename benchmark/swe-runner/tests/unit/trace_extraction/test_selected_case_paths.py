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

"""Explicit trace selections retain per-case execution counts."""

import json
from pathlib import Path

import pytest

from swe_runner.trace_extraction.analysis import analyze_trace_files
from swe_runner.trace_extraction.helpers import ExtractionError


def test_selected_parent_references_keep_cases_separate(tmp_path: Path) -> None:
    direct = []
    relative = []
    for name, tokens in (("alpha", 10), ("beta", 90)):
        case = tmp_path / name
        (case / "old").mkdir(parents=True)
        trace = case / "trace.json"
        trace.write_text(json.dumps({"total_input_tokens": tokens}), encoding="utf-8")
        direct.append(trace)
        relative.append(case / "old" / ".." / trace.name)

    scanned = analyze_trace_files(tmp_path)
    assert analyze_trace_files(tmp_path, trace_files=relative) == scanned
    assert analyze_trace_files(tmp_path, trace_files=direct + relative) == scanned


def test_selected_case_spellings_follow_directory_identity(tmp_path: Path) -> None:
    first = tmp_path / "Case" / "trace.json"
    first.parent.mkdir()
    first.write_text("{}", encoding="utf-8")
    other = tmp_path / "case" / first.name
    if not other.exists():
        other.parent.mkdir()
        try:
            other.hardlink_to(first)
        except OSError as exc:
            pytest.skip(f"hard links unavailable: {exc}")

    details, summaries = analyze_trace_files(tmp_path, trace_files=[first, other])
    expected = 1 if first.parent.samefile(other.parent) else 2
    assert len(details) == len(summaries) == expected


def test_selected_parent_reference_follows_directory_link(tmp_path: Path) -> None:
    case = tmp_path / "actual"
    (case / "child").mkdir(parents=True)
    trace = case / "trace.json"
    trace.write_text("{}", encoding="utf-8")
    link = tmp_path / "link"
    try:
        link.symlink_to(case / "child", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    selected = link / ".." / trace.name
    if not selected.exists() or not selected.samefile(trace):
        pytest.skip("platform normalizes parent references before following links")
    details, _ = analyze_trace_files(tmp_path, trace_files=[selected])
    assert [row["instance_id"] for row in details] == ["actual"]


def test_missing_component_is_not_normalized_away(tmp_path: Path) -> None:
    trace = tmp_path / "trace.json"
    trace.write_text("{}", encoding="utf-8")
    selected = tmp_path / "missing" / ".." / trace.name
    if selected.exists():
        pytest.skip("platform normalizes parent references before lookup")
    with pytest.raises(ExtractionError) as error:
        analyze_trace_files(tmp_path, trace_files=[selected])
    assert str(selected) in str(error.value)
    assert isinstance(error.value.__cause__, FileNotFoundError)
