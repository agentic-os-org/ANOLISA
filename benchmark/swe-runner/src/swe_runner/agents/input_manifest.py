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

"""Agent-specific input manifest collector registry."""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.agents.registry import _dedupe, iter_input_manifest_collectors


@dataclass(frozen=True)
class CollectedInputManifest:
    """Input manifest fields contributed by an agent collector."""

    files: dict[str, Any] = field(default_factory=dict)
    sections: dict[str, Any] = field(default_factory=dict)


InputManifestCollector = Callable[[PreparedAgentRun, Mapping[str, object]], CollectedInputManifest]

_LEGACY_REGISTERED_COLLECTORS: list[InputManifestCollector] = []


class _ReadOnlyMetadata(Mapping[str, object]):
    """Read-only metadata view that merges back as a plain dictionary."""

    def __init__(self, data: dict[str, object]) -> None:
        self._data = data

    def __getitem__(self, key: str) -> object:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __deepcopy__(self, memo: dict[int, Any]) -> dict[str, object]:
        result = copy.deepcopy(self._data, memo)
        memo[id(self)] = result
        return result


def register_input_manifest_collector(collector: InputManifestCollector) -> None:
    """Register an agent-specific input manifest collector.

    Prefer declaring collectors through ``AgentDescriptor``. This function
    remains for third-party code using the old extension point.
    """
    if collector not in _LEGACY_REGISTERED_COLLECTORS:
        _LEGACY_REGISTERED_COLLECTORS.append(collector)


def collect_input_manifest(prepared: PreparedAgentRun, metadata: Mapping[str, object]) -> CollectedInputManifest:
    """Collect agent-specific input manifest files and sections."""
    collectors = _dedupe(
        (
            *(cast(InputManifestCollector, collector) for collector in iter_input_manifest_collectors()),
            *_LEGACY_REGISTERED_COLLECTORS,
        )
    )
    collected_items: list[CollectedInputManifest] = []
    for collector in collectors:
        readonly_metadata: Mapping[str, object] = _ReadOnlyMetadata(copy.deepcopy(dict(metadata)))
        result = collector(prepared, readonly_metadata)
        if not isinstance(result, CollectedInputManifest):
            raise TypeError(
                f"Input manifest collector {collector!r} must return CollectedInputManifest, "
                f"got {type(result).__name__}"
            )
        collected_items.append(result)
    return _merge_collected_input_manifests(collected_items)


def _deep_merge_mapping(target: dict[str, Any], incoming: Mapping[str, Any]) -> None:
    for key, value in incoming.items():
        existing = target.get(key)
        if isinstance(existing, dict) and isinstance(value, Mapping):
            _deep_merge_mapping(existing, value)
        else:
            target[key] = copy.deepcopy(value)


def _merge_collected_input_manifests(items: list[CollectedInputManifest]) -> CollectedInputManifest:
    files: dict[str, Any] = {}
    sections: dict[str, Any] = {}
    for item in items:
        if not isinstance(item, CollectedInputManifest):
            raise TypeError(
                f"Expected CollectedInputManifest item, got {type(item).__name__}"
            )
        _deep_merge_mapping(files, item.files)
        _deep_merge_mapping(sections, item.sections)
    return CollectedInputManifest(files=files, sections=sections)
