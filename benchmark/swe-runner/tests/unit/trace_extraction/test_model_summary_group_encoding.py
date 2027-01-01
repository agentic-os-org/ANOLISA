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

"""Unit tests for unambiguous model group label encoding."""

from swe_runner.trace_extraction import analysis


def test_escape_component_leaves_plain_name() -> None:
    assert analysis._escape_model_component("model-a") == "model-a"


def test_escape_component_escapes_semicolon() -> None:
    assert analysis._escape_model_component("A;B") == r"A\;B"


def test_escape_component_escapes_backslash() -> None:
    assert analysis._escape_model_component(r"A\B") == r"A\\B"


def test_escape_component_escapes_backslash_before_semicolon() -> None:
    assert analysis._escape_model_component(r"A\;B") == r"A\\\;B"


def test_escape_component_handles_empty_string() -> None:
    assert analysis._escape_model_component("") == ""


def test_escape_component_escapes_repeated_semicolons() -> None:
    assert analysis._escape_model_component(";;") == r"\;\;"


def test_is_recorded_model_rejects_non_strings() -> None:
    for value in (None, 7, [], {}):
        assert not analysis._is_recorded_model(value)


def test_is_recorded_model_rejects_blank_strings() -> None:
    for value in ("", "  ", "\t"):
        assert not analysis._is_recorded_model(value)


def test_is_recorded_model_accepts_nonblank_strings() -> None:
    assert analysis._is_recorded_model("A")
    assert analysis._is_recorded_model(" A ")


def test_raw_model_names_keeps_first_seen_order() -> None:
    assert analysis._raw_model_names({"models": ["b", "a", "b", "A"]}) == ["b", "a", "A"]


def test_raw_model_names_keeps_models_string() -> None:
    assert analysis._raw_model_names({"models": "A;B", "model": "unused"}) == ["A;B"]


def test_raw_model_names_ignores_blank_models_list() -> None:
    assert analysis._raw_model_names({"models": [" "], "model": "A"}) == ["A"]


def test_raw_model_names_falls_back_to_steps() -> None:
    steps = [{"model": "b"}, {"model": "b"}, None, {"model": "a"}]
    assert analysis._raw_model_names({"steps": steps}) == ["b", "a"]


def test_raw_model_names_ignores_invalid_steps() -> None:
    assert analysis._raw_model_names({"models": 42, "steps": True}) == []


def test_raw_model_names_returns_empty_without_metadata() -> None:
    assert analysis._raw_model_names({}) == []


def test_format_model_group_joins_escaped_parts() -> None:
    assert analysis._format_model_group(["A;B", "C"]) == r"A\;B;C"


def test_format_model_group_handles_empty_parts() -> None:
    assert analysis._format_model_group(["", "A", ""]) == "A"
    assert analysis._format_model_group([]) == ""


def test_extract_model_value_escapes_models_string() -> None:
    assert analysis._extract_model_value({"models": "A;B"}) == r"A\;B"


def test_extract_model_value_escapes_single_model() -> None:
    assert analysis._extract_model_value({"model": "A;B"}) == r"A\;B"


def test_extract_model_value_escapes_one_element_list() -> None:
    assert analysis._extract_model_value({"models": ["A;B"]}) == r"A\;B"


def test_extract_model_value_escapes_step_model() -> None:
    assert analysis._extract_model_value({"steps": [{"model": "A;B"}]}) == r"A\;B"


def test_extract_model_value_preserves_plain_combination() -> None:
    assert analysis._extract_model_value({"models": ["A", "B"]}) == "A;B"


def test_extract_model_value_preserves_empty_value() -> None:
    assert analysis._extract_model_value({"model": " "}) == ""
