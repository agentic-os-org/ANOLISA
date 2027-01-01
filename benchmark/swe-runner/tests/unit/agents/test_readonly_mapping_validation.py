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

"""Constructor validation tests for ReadOnlyMapping."""

from __future__ import annotations

from collections.abc import Iterator, Mapping

import pytest

from swe_runner.agents.readonly_mapping import ReadOnlyMapping


def test_constructor_rejects_non_mapping_values() -> None:
    for value in (None, [], [("a", 1)], "text", 3, b"bytes"):
        with pytest.raises(TypeError, match="requires a mapping"):
            ReadOnlyMapping(value)  # type: ignore[arg-type]


def test_constructor_rejects_non_string_keys() -> None:
    for value in ({1: "a"}, {b"k": "a"}, {None: "a"}, {(1, 2): "a"}):
        with pytest.raises(TypeError, match="keys must be strings"):
            ReadOnlyMapping(value)  # type: ignore[arg-type]


def test_constructor_accepts_plain_dict_with_string_keys() -> None:
    view = ReadOnlyMapping({"a": 1, "b": "two", "c": None})
    assert dict(view.items()) == {"a": 1, "b": "two", "c": None}


def test_constructor_accepts_mapping_subclass() -> None:
    class CustomMapping(Mapping[str, object]):
        def __init__(self, data: dict[str, object]) -> None:
            self._data = data

        def __getitem__(self, key: str) -> object:
            return self._data[key]

        def __iter__(self) -> Iterator[str]:
            return iter(self._data)

        def __len__(self) -> int:
            return len(self._data)

    source = {"nested": {"k": 1}}
    view = ReadOnlyMapping(CustomMapping(source))
    source["nested"]["k"] = 2
    assert view["nested"] == {"k": 1}


def test_constructor_accepts_empty_mapping_and_mappingproxy() -> None:
    from types import MappingProxyType

    assert dict(ReadOnlyMapping({}).items()) == {}
    assert dict(ReadOnlyMapping(MappingProxyType({"a": 1})).items()) == {"a": 1}


def test_constructor_snapshots_before_returning_view() -> None:
    source = {"a": [1], "b": {"c": 2}}
    view = ReadOnlyMapping(source)
    source["a"].append(2)
    source["b"]["c"] = 3
    assert view["a"] == [1]
    assert view["b"] == {"c": 2}


def test_constructor_validation_happens_before_snapshot() -> None:
    source = {1: "bad"}
    with pytest.raises(TypeError):
        ReadOnlyMapping(source)  # type: ignore[arg-type]
    source[2] = "still bad"
    assert 1 in source and 2 in source


def test_constructor_rejects_multiple_non_mapping_sequences() -> None:
    for value in ((1, 2), {"a", "b"}, iter([("a", 1)])):
        with pytest.raises(TypeError, match="requires a mapping"):
            ReadOnlyMapping(value)  # type: ignore[arg-type]


def test_constructor_rejects_mixed_key_types() -> None:
    for key in (1, 2, b"x", None, ("a",)):
        with pytest.raises(TypeError, match="keys must be strings"):
            ReadOnlyMapping({"ok": 1, key: "bad"})  # type: ignore[dict-item]


def test_constructor_snapshots_multiple_nested_containers() -> None:
    source = {"list": [1], "dict": {"k": 2}, "tuple": ([3],)}
    view = ReadOnlyMapping(source)
    source["list"].append(4)
    source["dict"]["k"] = 5
    source["tuple"][0].append(6)
    assert view["list"] == [1]
    assert view["dict"] == {"k": 2}
    assert view["tuple"] == ([3],)
