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

"""Agent run metadata collection registry."""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import cast

from swe_runner.agents.readonly_mapping import ReadOnlyMapping
from swe_runner.agents.registry import _dedupe, iter_metadata_collectors


@dataclass(frozen=True)
class CollectedMetadata:
    """Metadata fields contributed by common runner artifacts and agent collectors."""

    instance_result_fields: dict[str, str] = field(default_factory=dict)
    run_metadata_mappings: dict[str, str] = field(default_factory=dict)


MetadataCollector = Callable[[Mapping[str, object]], CollectedMetadata]

_LEGACY_REGISTERED_COLLECTORS: list[MetadataCollector] = []


def register_metadata_collector(collector: MetadataCollector) -> None:
    """Register an agent-specific metadata collector.

    Prefer declaring collectors through ``AgentDescriptor``. This function
    remains for third-party code using the old extension point.
    """
    if collector not in _LEGACY_REGISTERED_COLLECTORS:
        _LEGACY_REGISTERED_COLLECTORS.append(collector)


def collect_result_metadata(metadata: Mapping[str, object]) -> CollectedMetadata:
    """Collect nonblank string fields in registration order.

    The last valid value wins independently for each output. Keep the original
    agent metadata intact for the summary and for subsequent collectors.
    """
    return _merge_collected_metadata(_iter_collected_metadata(metadata))


def _iter_collected_metadata(metadata: Mapping[str, object]) -> Iterator[CollectedMetadata]:
    # Consume each contribution before another collector can reuse its dicts.
    # The frozen dataclass only protects the field bindings.
    collectors = _dedupe(
        (
            *(cast(MetadataCollector, collector) for collector in iter_metadata_collectors()),
            *_LEGACY_REGISTERED_COLLECTORS,
        )
    )
    yield _collect_common_metadata(metadata)
    for collector in collectors:
        readonly_metadata: Mapping[str, object] = ReadOnlyMapping(copy.deepcopy(dict(metadata)))
        result = collector(readonly_metadata)
        if not isinstance(result, CollectedMetadata):
            raise TypeError(
                f"Metadata collector {collector!r} must return CollectedMetadata, got {type(result).__name__}"
            )
        yield result


def _collect_common_metadata(metadata: Mapping[str, object]) -> CollectedMetadata:
    session_id = metadata.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return CollectedMetadata()
    return CollectedMetadata(
        instance_result_fields={"session_id": session_id},
        run_metadata_mappings={"session_ids": session_id},
    )


def _merge_metadata_entries(
    target: dict[str, str],
    entries: object,
    *,
    field_name: str,
) -> None:
    """Apply the run metadata writer's entry rules before resolving collisions."""
    if not isinstance(entries, Mapping):
        raise TypeError(f"CollectedMetadata.{field_name} must be a mapping, got {type(entries).__name__}")

    # RunReport validates its string mappings before the snapshot writer can
    # omit bad entries. Filtering after update would also lose earlier values.
    for key, value in entries.items():
        if not isinstance(key, str) or not key.strip():
            continue
        if not isinstance(value, str) or not value.strip():
            continue
        # Whitespace can be part of a literal path or an extension's key.
        target[key] = value


def _merge_collected_metadata(items: Iterable[CollectedMetadata]) -> CollectedMetadata:
    instance_result_fields: dict[str, str] = {}
    run_metadata_mappings: dict[str, str] = {}
    for item in items:
        if not isinstance(item, CollectedMetadata):
            raise TypeError(f"Expected CollectedMetadata item, got {type(item).__name__}")
        _merge_metadata_entries(
            instance_result_fields,
            item.instance_result_fields,
            field_name="instance_result_fields",
        )
        _merge_metadata_entries(
            run_metadata_mappings,
            item.run_metadata_mappings,
            field_name="run_metadata_mappings",
        )
    return CollectedMetadata(
        instance_result_fields=instance_result_fields,
        run_metadata_mappings=run_metadata_mappings,
    )
