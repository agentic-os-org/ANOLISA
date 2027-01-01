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

"""End-to-end model summary tests for literal separator names."""

import csv
import json
from pathlib import Path
from typing import Any

from swe_runner.trace_extraction import export
from swe_runner.trace_extraction.analysis import analyze_trace_files


def _trace(root: Path, instance: str, number: int, **values: Any) -> None:
    directory = root / instance
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"trace{number}.json").write_text(json.dumps(values), encoding="utf-8")


def _rows(root: Path, output: Path) -> list[dict[str, str]]:
    export.write_trace_analysis_csvs(root, output)
    with (output / "trace_model_summary.csv").open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


def _by_label(root: Path, output: Path) -> dict[str, dict[str, str]]:
    return {row["模型"]: row for row in _rows(root, output)}


def test_issue_reproducer_separates_literal_semicolon_from_combination(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, model="A;B", total_input_tokens=7)
    _trace(root, "two", 1, models=["A", "B"], total_input_tokens=23)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r"A\;B", "A;B"}
    assert rows[r"A\;B"]["总输入Token数"] == "7"
    assert rows["A;B"]["总输入Token数"] == "23"


def test_literal_semicolon_rows_have_single_execution_and_case(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, model="A;B", total_input_tokens=7)
    _trace(root, "two", 1, models=["A", "B"], total_input_tokens=23)
    rows = _by_label(root, tmp_path / "report")
    assert {label: (row["用例数"], row["执行次数"]) for label, row in rows.items()} == {
        r"A\;B": ("1", "1"),
        "A;B": ("1", "1"),
    }


def test_one_element_models_list_with_semicolon_is_distinct(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, models=["A;B"], total_input_tokens=11)
    _trace(root, "two", 1, models=["A", "B"], total_input_tokens=23)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r"A\;B", "A;B"}
    assert rows[r"A\;B"]["总输入Token数"] == "11"


def test_models_string_with_semicolon_is_distinct(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, models="A;B", total_input_tokens=13)
    _trace(root, "two", 1, models=["A", "B"], total_input_tokens=23)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r"A\;B", "A;B"}
    assert rows["A;B"]["执行次数"] == "1"


def test_step_level_semicolon_model_is_distinct(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, steps=[{"model": "A;B"}], total_input_tokens=17)
    _trace(root, "two", 1, models=["A", "B"], total_input_tokens=23)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r"A\;B", "A;B"}
    assert rows[r"A\;B"]["总输入Token数"] == "17"


def test_literal_semicolon_matches_itself_across_trace_shapes(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, model="A;B", total_input_tokens=7)
    _trace(root, "two", 1, models=["A;B"], total_input_tokens=5)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r"A\;B"}
    assert rows[r"A\;B"]["总输入Token数"] == "12"
    assert rows[r"A\;B"]["执行次数"] == "2"


def test_two_special_components_do_not_collide_with_single_joined_name(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "combo", 1, models=["A;B", "C;D"], total_input_tokens=10)
    _trace(root, "plain", 1, models=["A", "B", "C", "D"], total_input_tokens=20)
    _trace(root, "single", 1, model="A;B;C;D", total_input_tokens=30)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r"A\;B;C\;D", "A;B;C;D", r"A\;B\;C\;D"}


def test_mixed_special_and_plain_combinations_do_not_collide(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "first", 1, models=["A;B", "C"], total_input_tokens=1)
    _trace(root, "second", 1, models=["A", "B;C"], total_input_tokens=2)
    _trace(root, "third", 1, models=["A", "B", "C"], total_input_tokens=3)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r"A\;B;C", r"A;B\;C", "A;B;C"}


def test_literal_backslash_semicolon_is_distinct_from_backslash_combo(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "single", 1, model=r"A\;B", total_input_tokens=5)
    _trace(root, "combo", 1, models=["A\\", "B"], total_input_tokens=7)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r"A\\\;B", r"A\\;B"}


def test_backslash_model_with_semicolon_is_distinct_from_combo(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "single", 1, model=r"A\B;C", total_input_tokens=5)
    _trace(root, "combo", 1, models=[r"A\B", "C"], total_input_tokens=7)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r"A\\B\;C", r"A\\B;C"}


def test_repeated_semicolon_model_dedupes_within_models_list(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "case", 1, models=["A;B", "A;B"], total_input_tokens=9)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r"A\;B"}
    assert rows[r"A\;B"]["执行次数"] == "1"


def test_semicolon_name_shared_between_models_list_and_steps(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, models=["A;B"], total_input_tokens=4)
    _trace(root, "two", 1, steps=[{"model": "A;B"}], total_input_tokens=6)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r"A\;B"}
    assert rows[r"A\;B"]["总输入Token数"] == "10"
    assert rows[r"A\;B"]["执行次数"] == "2"


def test_plain_model_combination_format_is_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "case", 1, models=["A", "B"], total_input_tokens=23)
    rows = _by_label(root, tmp_path / "report")
    assert list(rows) == ["A;B"]
    assert rows["A;B"]["总输入Token数"] == "23"


def test_one_element_plain_models_list_matches_single_model(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, model="A", total_input_tokens=7)
    _trace(root, "two", 1, models=["A"], total_input_tokens=5)
    rows = _by_label(root, tmp_path / "report")
    assert list(rows) == ["A"]
    assert rows["A"]["总输入Token数"] == "12"
    assert rows["A"]["执行次数"] == "2"


def test_plain_models_list_and_steps_share_group(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, models=["A", "B"], total_input_tokens=7)
    _trace(root, "two", 1, steps=[{"model": "A"}, {"model": "B"}], total_input_tokens=9)
    rows = _by_label(root, tmp_path / "report")
    assert list(rows) == ["A;B"]
    assert rows["A;B"]["总输入Token数"] == "16"


def test_blank_and_missing_models_stay_unknown_group(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, total_input_tokens=1)
    _trace(root, "two", 1, model="  ", total_input_tokens=2)
    rows = _by_label(root, tmp_path / "report")
    assert list(rows) == [""]
    assert rows[""]["执行次数"] == "2"


def test_plain_models_string_single_model_is_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "case", 1, models="A", total_input_tokens=7)
    rows = _by_label(root, tmp_path / "report")
    assert list(rows) == ["A"]
    assert rows["A"]["总输入Token数"] == "7"


def test_detail_rows_escape_literal_semicolon_model(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, model="A;B", total_input_tokens=7)
    _trace(root, "two", 1, models=["A", "B"], total_input_tokens=23)
    details, _ = analyze_trace_files(root)
    assert {row["model"] for row in details} == {r"A\;B", "A;B"}


def test_summary_totals_do_not_mix_escaped_and_combination_groups(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, model="A;B", total_input_tokens=7)
    _trace(root, "two", 1, models=["A", "B"], total_input_tokens=23)
    _trace(root, "three", 1, models=["A;B"], total_input_tokens=5)
    rows = _by_label(root, tmp_path / "report")
    assert {label: row["总输入Token数"] for label, row in rows.items()} == {
        r"A\;B": "12",
        "A;B": "23",
    }


def test_multiple_semicolons_escape_consistently(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "single", 1, model="A;B;C", total_input_tokens=10)
    _trace(root, "left", 1, models=["A;B", "C"], total_input_tokens=20)
    _trace(root, "right", 1, models=["A", "B;C"], total_input_tokens=30)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r"A\;B\;C", r"A\;B;C", r"A;B\;C"}


def test_surrounding_spaces_in_literal_semicolon_model_are_preserved(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    _trace(root, "one", 1, model=" A;B ", total_input_tokens=7)
    _trace(root, "two", 1, models=["A", "B"], total_input_tokens=23)
    rows = _by_label(root, tmp_path / "report")
    assert set(rows) == {r" A\;B ", "A;B"}
    assert rows[r" A\;B "]["总输入Token数"] == "7"
