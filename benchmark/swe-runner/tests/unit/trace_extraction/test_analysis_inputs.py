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

"""Input file failures use the trace analyzer's actionable error contract."""

import json
import math
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.trace_extraction.analysis import _usage_samples, analyze_trace_files, validate_trim_ratio
from swe_runner.trace_extraction.helpers import ExtractionError


@pytest.mark.parametrize("content", ["[]", "null", "42", '"text"', "false"])
def test_nonobject_trace_reports_filename(tmp_path: Path, content: str) -> None:
    path = tmp_path / "trace.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(ExtractionError, match="object") as error:
        analyze_trace_files(tmp_path, trace_files=[path])

    assert str(path) in str(error.value)


@pytest.mark.parametrize("content", [b"\xff", b"{not json"])
def test_decoding_and_syntax_errors_report_filename(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "trace.json"
    path.write_bytes(content)

    with pytest.raises(ExtractionError) as error:
        analyze_trace_files(tmp_path, trace_files=[path])

    assert str(path) in str(error.value)
    assert error.value.__cause__ is not None


@pytest.mark.parametrize(
    ("content", "key"),
    [
        (
            '{"session_id":"fixture","total_input_tokens":14,"total_input_tokens":140,"total_output_tokens":2}',
            "total_input_tokens",
        ),
        (r'{"tool_calls":{"read":1,"r\u0065ad":2}}', "read"),
    ],
)
@pytest.mark.parametrize("selected", [False, True])
def test_duplicate_trace_field_reports_path_and_key(tmp_path: Path, content: str, key: str, selected: bool) -> None:
    path = tmp_path / "case" / "trace-original.json"
    path.parent.mkdir()
    path.write_text(content, encoding="utf-8")

    with pytest.raises(ExtractionError, match="duplicate") as error:
        analyze_trace_files(tmp_path, trace_files=[path] if selected else None)

    assert str(path) in str(error.value)
    assert repr(key) in str(error.value)


def test_same_field_in_distinct_objects_is_valid(tmp_path: Path) -> None:
    path = tmp_path / "trace.json"
    path.write_text('{"steps":[{"tokens":1},{"tokens":2}],"total_input_tokens":14}', encoding="utf-8")

    details, _ = analyze_trace_files(tmp_path, trace_files=[path])

    assert details[0]["total_input_tokens"] == 14


def test_missing_selected_trace_reports_filename(tmp_path: Path) -> None:
    path = tmp_path / "missing.json"
    with pytest.raises(ExtractionError) as error:
        analyze_trace_files(tmp_path, trace_files=[path])
    assert str(path) in str(error.value)
    assert isinstance(error.value.__cause__, FileNotFoundError)


def test_unreadable_trace_preserves_cause(tmp_path: Path) -> None:
    path = tmp_path / "trace.json"
    with patch.object(Path, "read_text", side_effect=PermissionError("read denied")):
        with pytest.raises(ExtractionError) as error:
            analyze_trace_files(tmp_path, trace_files=[path])
    assert str(path) in str(error.value)
    assert isinstance(error.value.__cause__, PermissionError)


@pytest.mark.parametrize("selected", [False, True])
def test_resolve_failure_reports_trace_filename(tmp_path: Path, selected: bool) -> None:
    path = tmp_path / "case" / "trace.json"
    path.parent.mkdir()
    path.write_text("{}", encoding="utf-8")
    kwargs = {"trace_files": [path]} if selected else {}

    with patch.object(Path, "resolve", side_effect=PermissionError("resolve denied")):
        with pytest.raises(ExtractionError) as error:
            analyze_trace_files(tmp_path, **kwargs)

    assert str(path) in str(error.value)
    assert isinstance(error.value.__cause__, PermissionError)


def test_trace_root_must_be_a_directory(tmp_path: Path) -> None:
    path = tmp_path / "root.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ExtractionError, match="directory") as error:
        analyze_trace_files(path)
    assert str(path) in str(error.value)


def test_valid_trace_results_are_preserved(tmp_path: Path) -> None:
    path = tmp_path / "case" / "trace.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps({"session_id": "session", "models": ["model"], "total_input_tokens": 10, "total_output_tokens": 2, "total_steps": 1}),
        encoding="utf-8",
    )

    details, summaries = analyze_trace_files(tmp_path)

    assert details == [{"instance_id": "case", "task_id": "session", "model": "model", "total_input_tokens": 10, "total_output_tokens": 2, "total_steps": 1}]
    assert summaries[0]["execution_count"] == 1
    assert summaries[0]["avg_total_tokens"] == "12.00"


@pytest.mark.parametrize("selected", [False, True])
def test_hardlinked_trace_counts_once_per_case(tmp_path: Path, selected: bool) -> None:
    case = tmp_path / "case"
    case.mkdir()
    first = case / "trace-1.json"
    first.write_text('{"total_input_tokens":100,"total_output_tokens":0}', encoding="utf-8")
    second = case / "trace-2.json"
    second.write_text('{"total_input_tokens":300,"total_output_tokens":0}', encoding="utf-8")
    alias = case / "trace-latest.json"
    other = tmp_path / "other" / first.name
    other.parent.mkdir()
    try:
        alias.hardlink_to(first)
        other.hardlink_to(first)
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")
    copy = other.with_name(second.name)
    copy.write_bytes(first.read_bytes())

    files = [other, copy, alias, second, first] if selected else None
    details, summaries = analyze_trace_files(tmp_path, trace_files=files)

    assert [row["total_input_tokens"] for row in details] == [100, 300, 100, 100]
    assert [row["execution_count"] for row in summaries] == [2, 2]
    assert [row["avg_input_tokens"] for row in summaries] == ["200.00", "100.00"]


def test_directory_scan_deduplicates_symlink_aliases_per_case(tmp_path: Path) -> None:
    case = tmp_path / "case"
    case.mkdir()
    first = case / "trace-1.json"
    second = case / "trace-2.json"
    first.write_text(
        json.dumps({"session_id": "s1", "total_input_tokens": 100, "total_output_tokens": 0}),
        encoding="utf-8",
    )
    second.write_text(
        json.dumps({"session_id": "s2", "total_input_tokens": 300, "total_output_tokens": 0}),
        encoding="utf-8",
    )
    alias = case / "trace-recent.json"
    try:
        alias.symlink_to(first)
    except OSError as error:
        pytest.skip(f"symlinks unavailable: {error}")

    details, summaries = analyze_trace_files(tmp_path)

    assert [row["total_input_tokens"] for row in details] == [100, 300]
    assert summaries[0]["execution_count"] == 2
    assert summaries[0]["avg_input_tokens"] == "200.00"

    selected, selected_summaries = analyze_trace_files(tmp_path, trace_files=[first, second, alias])
    assert [row["total_input_tokens"] for row in selected] == [100, 300]
    assert selected_summaries[0]["execution_count"] == 2


def test_cli_reports_nonobject_trace_as_normal_error(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from swe_runner.cli import app

    trace_root = tmp_path / "traces"
    path = trace_root / "case" / "trace.json"
    path.parent.mkdir(parents=True)
    path.write_text("[]", encoding="utf-8")

    result = CliRunner().invoke(app, ["analyze-traces", "--trace-root", str(trace_root), "--output", str(tmp_path / "output")])

    assert result.exit_code == 1
    assert str(path) in result.output.replace("\n", "")
    assert "JSON object" in result.output
    assert "AttributeError" not in result.output


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("alias_name", ["a-first", "z-last"])
def test_case_alias_after_restoring_the_recorded_id(tmp_path: Path, selected: bool, alias_name: str) -> None:
    case = tmp_path / "lib_v1"
    case.mkdir()
    alias = tmp_path / alias_name
    try:
        alias.symlink_to(case, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    paths = []
    for name, tokens in (("trace1.json", 10), ("trace2.json", 30)):
        trace = case / name
        trace.write_text(
            json.dumps({"source": "openclaw-jsonl", "issue_id": "lib+v1", "total_input_tokens": tokens}),
            encoding="utf-8",
        )
        paths.append(trace)
    # A legacy trace still takes its logical case from each directory.
    legacy = case / "trace3.json"
    legacy.write_text('{"total_input_tokens": 70}', encoding="utf-8")
    files = [*paths, alias / paths[0].name, legacy, alias / legacy.name] if selected else None

    details, summaries = analyze_trace_files(tmp_path, trace_files=files, include_metrics=True)

    by_id = {row["instance_id"]: row for row in summaries}
    assert by_id["lib+v1"]["execution_count"] == 2
    assert by_id["lib+v1"]["avg_input_tokens"] == "20.00"
    assert by_id[alias_name]["execution_count"] == by_id["lib_v1"]["execution_count"] == 1
    assert len(details) == 4


@pytest.mark.parametrize(
    "bad_ratio",
    [
        False,
        True,
        None,
        "0.1",
        math.nan,
        math.inf,
        -math.inf,
        -0.01,
        0.5,
        -1,
        1,
        pytest.param(10**400, id="pos-1e400"),
        pytest.param(-(10**400), id="neg-1e400"),
        pytest.param(10**5000, id="pos-1e5000"),
        pytest.param(-(10**5000), id="neg-1e5000"),
    ],
)
def test_validate_trim_ratio_rejects_booleans_non_numbers_and_out_of_range(
    tmp_path: Path, bad_ratio: object
) -> None:
    with pytest.raises(ExtractionError, match=r"trim_ratio must be in \[0, 0\.5\)"):
        validate_trim_ratio(bad_ratio)  # type: ignore[arg-type]

    case = tmp_path / "case"
    case.mkdir()
    (case / "trace-1.json").write_text('{"total_input_tokens": 10, "total_output_tokens": 5}', encoding="utf-8")
    with pytest.raises(ExtractionError, match=r"trim_ratio must be in \[0, 0\.5\)"):
        analyze_trace_files(tmp_path, trim_ratio=bad_ratio)  # type: ignore[arg-type]


@pytest.mark.parametrize("good_ratio", [0, 0.0, 0.1, 0.49])
def test_validate_trim_ratio_accepts_zero_and_finite_in_range_floats(good_ratio: float) -> None:
    validate_trim_ratio(good_ratio)


def test_usage_samples_excludes_booleans_from_integer_metrics() -> None:
    rows: list[dict[str, str | int]] = [
        {"total_steps": True, "total_input_tokens": False, "total_output_tokens": 5},
        {"total_steps": 3, "total_input_tokens": 10, "total_output_tokens": True},
        {"total_steps": 5, "total_input_tokens": 20, "total_output_tokens": 4},
    ]
    steps, inputs, outputs, totals = _usage_samples(rows)
    assert steps == [3, 5]
    assert inputs == [10, 20]
    assert outputs == [5, 4]
    assert totals == [24]


def test_analyze_trace_files_excludes_boolean_numeric_fields_from_summaries(tmp_path: Path) -> None:
    case = tmp_path / "case"
    case.mkdir()
    (case / "trace-1.json").write_text(
        json.dumps({"total_input_tokens": True, "total_output_tokens": 6, "llm_turn_count": True}),
        encoding="utf-8",
    )
    (case / "trace-2.json").write_text(
        json.dumps({"total_input_tokens": 10, "total_output_tokens": 4, "llm_turn_count": 4}),
        encoding="utf-8",
    )
    _, summaries = analyze_trace_files(tmp_path, include_metrics=True)
    assert summaries[0]["avg_input_tokens"] == "10.00"
    assert summaries[0]["avg_output_tokens"] == "5.00"
    assert summaries[0]["avg_llm_turn_count"] == "4.00"


def test_resolve_runtime_error_reports_trace_filename(tmp_path: Path) -> None:
    path = tmp_path / "case" / "trace.json"
    path.parent.mkdir()
    path.write_text("{}", encoding="utf-8")

    with (
        patch.object(Path, "resolve", side_effect=RuntimeError("Symlink loop")),
        pytest.raises(ExtractionError) as error,
    ):
        analyze_trace_files(tmp_path, trace_files=[path])

    assert str(path) in str(error.value)
    assert isinstance(error.value.__cause__, RuntimeError)
