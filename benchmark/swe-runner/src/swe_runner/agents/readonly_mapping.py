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

"""Read-only metadata views handed to agent extension collectors."""

from __future__ import annotations

import copy
from collections.abc import Iterator, Mapping
from typing import Any


def _validate_key(key: object) -> str:
    if not isinstance(key, str):
        raise TypeError(
            f"ReadOnlyMapping keys must be strings, got {type(key).__name__}"
        )
    return key


def _snapshot_mapping(data: Mapping[str, object]) -> dict[str, object]:
    if not isinstance(data, Mapping):
        raise TypeError(
            f"ReadOnlyMapping requires a mapping, got {type(data).__name__}"
        )
    snapshot: dict[str, object] = {}
    for key, value in data.items():
        snapshot[_validate_key(key)] = value
    return copy.deepcopy(snapshot)


def _copy_mapping(
    data: Mapping[str, object], memo: dict[int, Any] | None = None
) -> dict[str, object]:
    if memo is None:
        return copy.deepcopy(dict(data))
    return copy.deepcopy(dict(data), memo)


class ReadOnlyMapping(Mapping[str, object]):
    """Read-only metadata view that merges back as a plain dictionary.

    Collectors receive the metadata of one result or manifest as a mapping
    they cannot mutate. ``MappingProxyType`` is not deep-copyable, so a
    collector that keeps a defensive snapshot would fail with ``TypeError``;
    this view copies to a plain dictionary instead.
    """

    def __init__(self, data: Mapping[str, object]) -> None:
        self._data = _snapshot_mapping(data)

    def __getitem__(self, key: str) -> object:
        if key not in self._data:
            raise KeyError(key)
        return copy.deepcopy(self._data[key])

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def copy(self) -> dict[str, object]:
        """Return an isolated plain dictionary copy."""
        if not self._data:
            return {}
        return _copy_mapping(self._data)

    def __deepcopy__(self, memo: dict[int, Any]) -> dict[str, object]:
        if id(self) in memo:
            return memo[id(self)]
        result = _copy_mapping(self._data, memo)
        memo[id(self)] = result
        return result
