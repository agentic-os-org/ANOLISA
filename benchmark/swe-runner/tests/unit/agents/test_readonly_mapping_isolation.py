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

"""Isolation tests for the read-only metadata mapping."""

from __future__ import annotations

import copy
from types import MappingProxyType

from swe_runner.agents.readonly_mapping import ReadOnlyMapping


def test_mutating_source_mapping_does_not_change_view() -> None:
    source = {"session_id": "sess-1", "nested": {"k": 1}}
    view = ReadOnlyMapping(source)
    source["session_id"] = "changed"
    source["added"] = "later"
    source["nested"]["k"] = 2
    assert view["session_id"] == "sess-1"
    assert "added" not in view
    assert view["nested"] == {"k": 1}


def test_mutating_returned_nested_value_does_not_change_view() -> None:
    view = ReadOnlyMapping({"nested": {"items": [1, 2]}})
    nested = view["nested"]
    nested["items"].append(3)
    nested["new"] = True
    assert view["nested"] == {"items": [1, 2]}


def test_mutating_copy_does_not_change_view_or_source() -> None:
    source = {"nested": {"k": 1}, "items": [1]}
    view = ReadOnlyMapping(source)
    snapshot = view.copy()
    snapshot["nested"]["k"] = 99
    snapshot["items"].append(2)
    snapshot["extra"] = "x"
    assert view["nested"] == {"k": 1}
    assert view["items"] == [1]
    assert "extra" not in view
    assert source == {"nested": {"k": 1}, "items": [1]}


def test_mutating_deepcopy_result_does_not_change_view() -> None:
    view = ReadOnlyMapping({"nested": {"k": 1}, "items": [1]})
    result = copy.deepcopy(view)
    assert isinstance(result, dict)
    result["nested"]["k"] = 2
    result["items"].append(2)
    assert view["nested"] == {"k": 1}
    assert view["items"] == [1]


def test_mappingproxy_source_is_snapshotted() -> None:
    backing = {"nested": {"k": 1}}
    view = ReadOnlyMapping(MappingProxyType(backing))
    backing["nested"]["k"] = 2
    assert view["nested"] == {"k": 1}


def test_nested_values_round_trip_through_copy_and_deepcopy() -> None:
    data = {
        "none": None,
        "number": 3,
        "list": [1, {"deep": True}],
        "tuple": ("a", "b"),
        "set": {"x", "y"},
        "nested": {"k": "v"},
    }
    view = ReadOnlyMapping(data)
    assert view.copy() == data
    assert copy.deepcopy(view) == data
    assert dict(view.items()) == data


def test_repeated_reads_return_independent_nested_values() -> None:
    view = ReadOnlyMapping({"nested": {"k": 1}})
    first = view["nested"]
    second = view["nested"]
    assert first == second
    assert first is not second
    first["k"] = 9
    assert second["k"] == 1


def test_deepcopy_memo_returns_same_copied_dict_for_repeated_reference() -> None:
    view = ReadOnlyMapping({"nested": {"k": 1}})
    copied = copy.deepcopy([view, view])
    assert copied[0] == copied[1]
    assert copied[0] is copied[1]
    copied[0]["nested"]["k"] = 2
    assert view["nested"] == {"k": 1}


def test_source_mutation_after_copy_does_not_affect_view() -> None:
    source = {"nested": {"k": 1}}
    view = ReadOnlyMapping(source)
    snapshot = view.copy()
    source["nested"]["k"] = 5
    assert snapshot["nested"] == {"k": 1}
    assert view["nested"] == {"k": 1}


def test_iteration_and_length_reflect_snapshot_keys() -> None:
    source = {"a": 1, "b": 2}
    view = ReadOnlyMapping(source)
    source["c"] = 3
    assert list(view) == ["a", "b"]
    assert len(view) == 2
    assert list(view.keys()) == ["a", "b"]


def test_missing_key_raises_key_error() -> None:
    view = ReadOnlyMapping({"a": 1})
    try:
        _ = view["missing"]
    except KeyError as exc:
        assert exc.args == ("missing",)
    else:
        raise AssertionError("expected KeyError")


def test_empty_mapping_copy_and_deepcopy_are_empty_dicts() -> None:
    view = ReadOnlyMapping({})
    assert view.copy() == {}
    assert copy.deepcopy(view) == {}
    assert len(view) == 0
    assert list(view) == []


def test_nested_list_mutation_does_not_leak_between_reads() -> None:
    view = ReadOnlyMapping({"items": [{"k": 1}]})
    items = view["items"]
    items[0]["k"] = 2
    items.append({"k": 3})
    assert view["items"] == [{"k": 1}]


def test_source_deletion_does_not_change_view() -> None:
    source = {"a": 1, "b": 2}
    view = ReadOnlyMapping(source)
    del source["a"]
    source.clear()
    assert view["a"] == 1
    assert view["b"] == 2
    assert len(view) == 2


def test_copy_returns_plain_dict_with_independent_containers() -> None:
    view = ReadOnlyMapping({"a": [1], "b": {"c": [2]}})
    snapshot = view.copy()
    assert type(snapshot) is dict
    snapshot["a"].append(2)
    snapshot["b"]["c"].append(3)
    assert view["a"] == [1]
    assert view["b"] == {"c": [2]}


def test_deepcopy_returns_plain_dict_and_isolates_nested_values() -> None:
    view = ReadOnlyMapping({"a": [1], "b": {"c": [2]}})
    copied = copy.deepcopy(view)
    assert type(copied) is dict
    copied["a"].append(2)
    copied["b"]["c"].append(3)
    assert view["a"] == [1]
    assert view["b"] == {"c": [2]}


def test_original_and_view_remain_equal_for_simple_scalars() -> None:
    for value in ("text", 1, 1.5, True, False, None):
        view = ReadOnlyMapping({"value": value})
        assert view["value"] == value
        assert view.copy() == {"value": value}


def test_multiple_views_from_same_source_are_independent() -> None:
    source = {"nested": {"k": 1}}
    first = ReadOnlyMapping(source)
    second = ReadOnlyMapping(source)
    source["nested"]["k"] = 2
    first.copy()["nested"]["k"] = 3
    assert second["nested"] == {"k": 1}
    assert first["nested"] == {"k": 1}


def test_each_scalar_type_survives_source_mutation() -> None:
    source = {"s": "a", "i": 1, "f": 1.5, "b": True, "n": None}
    view = ReadOnlyMapping(source)
    for key in source:
        source[key] = "changed"
    assert view["s"] == "a"
    assert view["i"] == 1
    assert view["f"] == 1.5
    assert view["b"] is True
    assert view["n"] is None
