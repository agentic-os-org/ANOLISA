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

"""Regression tests for deeply nested offline SWE trace and run metadata JSON."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from swe_runner.trace_extraction.analysis import analyze_trace_files
from swe_runner.trace_extraction.helpers import ExtractionError
from swe_runner.trace_extraction.plan import TraceCollectionPlan

DEEP_DEPTH = max(10000, sys.getrecursionlimit() * 2 + 100)


def _deep_object() -> str:
    return "{\"steps\":" + "[" * DEEP_DEPTH + "0" + "]" * DEEP_DEPTH + "}"


@pytest.mark.parametrize("selected", [False, True])
def test_deep_trace_reports_path_and_keeps_cause(tmp_path: Path, selected: bool) -> None:
    path = tmp_path / "case" / "trace1.json"
    path.parent.mkdir()
    path.write_text(_deep_object(), encoding="utf-8")

    with pytest.raises(ExtractionError) as error:
        analyze_trace_files(tmp_path, trace_files=[path] if selected else None)

    assert str(path) in str(error.value)
    assert isinstance(error.value.__cause__, RecursionError)


def test_deep_metadata_reports_path_and_keeps_cause(tmp_path: Path) -> None:
    metadata = tmp_path / "run_metadata.json"
    metadata.write_text(_deep_object(), encoding="utf-8")

    with pytest.raises(ExtractionError, match="Failed to load run metadata") as error:
        TraceCollectionPlan.resolve(run_metadata_path=metadata)

    assert str(metadata) in str(error.value)
    assert isinstance(error.value.__cause__, RecursionError)


def test_parse_json_column_returns_empty_for_deep_or_huge_json() -> None:
    from swe_runner.trace_extraction.helpers import parse_json_column

    assert parse_json_column("[" * DEEP_DEPTH + "]" * DEEP_DEPTH) == []
    assert parse_json_column("[" + "9" * 5000 + "]") == []
