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


class ReadOnlyMapping(Mapping[str, object]):
    """Read-only metadata view that merges back as a plain dictionary.

    Collectors receive the metadata of one result or manifest as a mapping
    they cannot mutate. ``MappingProxyType`` is not deep-copyable, so a
    collector that keeps a defensive snapshot would fail with ``TypeError``;
    this view copies to a plain dictionary instead.
    """

    def __init__(self, data: dict[str, object]) -> None:
        self._data = data

    def __getitem__(self, key: str) -> object:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def copy(self) -> dict[str, object]:
        """Return a plain dictionary copy, like ``mappingproxy.copy()``."""
        return dict(self._data)

    def __deepcopy__(self, memo: dict[int, Any]) -> dict[str, object]:
        result = copy.deepcopy(self._data, memo)
        memo[id(self)] = result
        return result
