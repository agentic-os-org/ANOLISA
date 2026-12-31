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
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.agents.readonly_mapping import ReadOnlyMapping
from swe_runner.agents.registry import _dedupe, iter_input_manifest_collectors


@dataclass(frozen=True)
class CollectedInputManifest:
    """Input manifest fields contributed by an agent collector."""

    files: dict[str, Any] = field(default_factory=dict)
    sections: dict[str, Any] = field(default_factory=dict)


InputManifestCollector = Callable[[PreparedAgentRun, Mapping[str, object]], CollectedInputManifest]

_LEGACY_REGISTERED_COLLECTORS: list[InputManifestCollector] = []


def register_input_manifest_collector(collector: InputManifestCollector) -> None:
    """Register an agent-specific input manifest collector.

    Prefer declaring collectors through ``AgentDescriptor``. This function
    remains for third-party code using the old extension point.
    """
    if collector not in _LEGACY_REGISTERED_COLLECTORS:
        _LEGACY_REGISTERED_COLLECTORS.append(collector)


def _readonly_metadata(metadata: Mapping[str, object]) -> ReadOnlyMapping:
    if not isinstance(metadata, Mapping):
        raise TypeError(f"Input manifest metadata must be a mapping, got {type(metadata).__name__}")
    for key in metadata:
        if not isinstance(key, str):
            raise TypeError("Input manifest metadata keys must be strings")
    return ReadOnlyMapping(copy.deepcopy(dict(metadata)))


def collect_input_manifest(prepared: PreparedAgentRun, metadata: Mapping[str, object]) -> CollectedInputManifest:
    """Collect agent-specific input manifest files and sections."""
    return _merge_collected_input_manifests(_iter_input_manifests(prepared, metadata))


def _iter_input_manifests(
    prepared: PreparedAgentRun, metadata: Mapping[str, object]
) -> Iterator[CollectedInputManifest]:
    # Merge each result before the next callback can reuse its nested containers.
    collectors = _dedupe(
        (
            *(cast(InputManifestCollector, collector) for collector in iter_input_manifest_collectors()),
            *_LEGACY_REGISTERED_COLLECTORS,
        )
    )
    for collector in collectors:
        readonly_metadata: Mapping[str, object] = _readonly_metadata(metadata)
        result = collector(prepared, readonly_metadata)
        if not isinstance(result, CollectedInputManifest):
            raise TypeError(
                f"Input manifest collector {collector!r} must return CollectedInputManifest, "
                f"got {type(result).__name__}"
            )
        yield result


def _validated_manifest_mapping(entries: object, field_name: str) -> Mapping[str, Any]:
    if not isinstance(entries, Mapping):
        raise TypeError(
            f"CollectedInputManifest.{field_name} must be a mapping, "
            f"got {type(entries).__name__}"
        )
    for key in entries:
        if not isinstance(key, str) or not key.strip():
            raise ValueError(
                f"CollectedInputManifest.{field_name} keys must be non-empty strings"
            )
    return entries


def _copy_manifest_value(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _copy_manifest_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_manifest_value(item) for item in value]
    return copy.deepcopy(value)


def _merge_mapping_entry(target: dict[str, Any], key: str, value: object) -> None:
    existing = target.get(key)
    if isinstance(existing, dict) and isinstance(value, Mapping):
        _deep_merge_mapping(existing, value)
        return
    target[key] = _copy_manifest_value(value)


def _deep_merge_mapping(target: dict[str, Any], incoming: Mapping[str, Any]) -> None:
    for key, value in incoming.items():
        _merge_mapping_entry(target, key, value)


def _merge_collected_input_manifests(items: Iterable[CollectedInputManifest]) -> CollectedInputManifest:
    files: dict[str, Any] = {}
    sections: dict[str, Any] = {}
    for item in items:
        if not isinstance(item, CollectedInputManifest):
            raise TypeError(
                f"Expected CollectedInputManifest item, got {type(item).__name__}"
            )
        files_mapping = _validated_manifest_mapping(item.files, "files")
        sections_mapping = _validated_manifest_mapping(item.sections, "sections")
        _deep_merge_mapping(files, files_mapping)
        _deep_merge_mapping(sections, sections_mapping)
    return CollectedInputManifest(files=files, sections=sections)
