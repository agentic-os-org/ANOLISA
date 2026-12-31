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

"""Run metadata payload construction and merging."""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

RUN_METADATA_CORE_KEYS: frozenset[str] = frozenset(
    {
        "started_at_ns",
        "ended_at_ns",
        "started_at",
        "ended_at",
        "agent_name",
        "agent_names",
        "workers",
        "instance_ids",
        "instance_count",
        "attempt_count",
        "succeeded",
        "failed",
        "run_count",
    }
)


@dataclass(frozen=True)
class RunMetadataSnapshot:
    """In-memory representation of one run's metadata contribution."""

    started_at_ns: int
    ended_at_ns: int
    agent_name: str
    workers: int
    instance_ids: list[str]
    succeeded: int
    metadata_mappings: dict[str, dict[str, str]] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        """Convert the snapshot into the persisted run metadata shape."""
        started_at_ns = _payload_timestamp_ns(self.started_at_ns)
        ended_at_ns = _payload_timestamp_ns(self.ended_at_ns)
        instance_ids = list(self.instance_ids)
        payload: dict[str, Any] = {
            "started_at_ns": started_at_ns,
            "ended_at_ns": ended_at_ns,
            "started_at": ns_to_iso(started_at_ns),
            "ended_at": ns_to_iso(ended_at_ns),
            "agent_name": self.agent_name,
            "workers": self.workers,
            "instance_ids": instance_ids,
            "instance_count": len(instance_ids),
            "attempt_count": len(instance_ids),
            "succeeded": self.succeeded,
            "failed": len(instance_ids) - self.succeeded,
            "run_count": 1,
        }
        owners = _mapping_owners(instance_ids)
        for key, values in self.metadata_mappings.items():
            if not isinstance(key, str) or not key.strip():
                continue
            if key in RUN_METADATA_CORE_KEYS:
                logger.warning("RUN_METADATA_RESERVED_KEY_IGNORED key=%s", key)
                continue
            sanitized_mapping = _sanitize_metadata_mapping(values, owners)
            if sanitized_mapping:
                payload[key] = sanitized_mapping
        return payload


_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_MAX_ISO_DELTA = dt.datetime.max.replace(tzinfo=dt.UTC) - _EPOCH
# Largest nanosecond timestamp that ``ns_to_iso`` can round half-up to
# microseconds without overflowing ``datetime.max``.
_MAX_TIMESTAMP_NS = (
    (_MAX_ISO_DELTA.days * 86_400 + _MAX_ISO_DELTA.seconds) * 1_000_000 + _MAX_ISO_DELTA.microseconds
) * 1_000 + 499


def ns_to_iso(ns: int) -> str:
    """Convert a nanosecond timestamp to UTC ISO-8601."""
    seconds, remainder = divmod(ns, 1_000_000_000)
    # Integer arithmetic only; see trace_extraction.helpers.ns_to_iso for why
    # the float conversion is not safe near the supported timestamp bounds.
    micros = (remainder + 500) // 1_000
    instant = _EPOCH + dt.timedelta(seconds=seconds, microseconds=micros)
    return instant.isoformat()


def merge_run_metadata(existing: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any]:
    """Merge a current run metadata payload into an existing payload."""
    if existing is None:
        return _sanitize_run_metadata_payload(current)

    # ``_safe_int`` maps an absent timestamp to 0, so a plain min/max would
    # drag the whole window to the Unix epoch whenever one side predates this
    # key (an older runner's file, or a hand-edited one) and widen the trace
    # window to every file on disk.
    started_at_ns = _earliest_timestamp(existing.get("started_at_ns"), current.get("started_at_ns"))
    ended_at_ns = _latest_timestamp(existing.get("ended_at_ns"), current.get("ended_at_ns"))
    # Filtering against the union would let a later batch redirect an
    # earlier case's session or profile without actually retrying it.
    old_ids = _instance_ids_for_merge(existing)
    new_ids = _instance_ids_for_merge(current)
    instance_ids = _ordered_unique_strings(old_ids + new_ids)
    existing_agent_names = existing.get("agent_names")
    current_agent_names = current.get("agent_names")
    agent_names = _ordered_unique_strings(
        [
            item
            for item in [
                *(_metadata_string_values(existing_agent_names) if isinstance(existing_agent_names, list) else []),
                existing.get("agent_name"),
                *(_metadata_string_values(current_agent_names) if isinstance(current_agent_names, list) else []),
                current.get("agent_name"),
            ]
            if isinstance(item, str) and item
        ]
    )

    merged: dict[str, Any] = {
        "started_at_ns": started_at_ns,
        "ended_at_ns": ended_at_ns,
        "started_at": ns_to_iso(started_at_ns),
        "ended_at": ns_to_iso(ended_at_ns),
        "agent_name": current.get("agent_name"),
        "workers": current.get("workers"),
        "instance_ids": instance_ids,
        "instance_count": len(instance_ids),
        "attempt_count": _attempt_count(existing) + _attempt_count(current),
        "succeeded": _safe_int(existing.get("succeeded")) + _safe_int(current.get("succeeded")),
        "failed": _safe_int(existing.get("failed")) + _safe_int(current.get("failed")),
        "run_count": _run_count(existing) + _run_count(current),
    }
    if agent_names:
        merged["agent_names"] = agent_names

    retained = set(old_ids)
    incoming = set(new_ids)
    # Only an explicit attempt list invalidates old evidence across all maps.
    if isinstance(current.get("instance_ids"), list):
        retained.difference_update(incoming)
    for key in sorted(set(_metadata_mapping_keys(existing)) | set(_metadata_mapping_keys(current))):
        metadata_mapping = _sanitize_metadata_mapping(existing.get(key), retained) or {}
        metadata_mapping.update(_sanitize_metadata_mapping(current.get(key), incoming) or {})
        if metadata_mapping:
            merged[key] = metadata_mapping
    return merged


def _valid_timestamp_ns(value: object) -> int | None:
    """Return *value* when it is a positive timestamp representable by ``ns_to_iso``."""
    candidate = _safe_int(value)
    if 0 < candidate <= _MAX_TIMESTAMP_NS:
        return candidate
    return None


def _payload_timestamp_ns(value: object) -> int:
    """Return a representable timestamp, falling back to the epoch."""
    return _valid_timestamp_ns(value) or 0


def _sanitize_run_metadata_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize timestamps and metadata mappings in a standalone run metadata payload."""
    sanitized: dict[str, Any] = {}
    owners = _mapping_owners(payload.get("instance_ids"))
    for key, value in payload.items():
        if key in RUN_METADATA_CORE_KEYS:
            if key in {"instance_ids", "agent_names"} and isinstance(value, list):
                sanitized[key] = list(value)
            else:
                sanitized[key] = value
            continue
        if not isinstance(key, str) or not key.strip():
            continue
        sanitized_mapping = _sanitize_metadata_mapping(value, owners)
        if sanitized_mapping:
            sanitized[key] = sanitized_mapping
    started_at_ns = _payload_timestamp_ns(payload.get("started_at_ns"))
    ended_at_ns = _payload_timestamp_ns(payload.get("ended_at_ns"))
    sanitized["started_at_ns"] = started_at_ns
    sanitized["ended_at_ns"] = ended_at_ns
    sanitized["started_at"] = ns_to_iso(started_at_ns)
    sanitized["ended_at"] = ns_to_iso(ended_at_ns)
    return sanitized


def _earliest_timestamp(*values: object) -> int:
    """Return the smallest valid timestamp, ignoring absent or unrepresentable ones."""
    known = [candidate for value in values if (candidate := _valid_timestamp_ns(value)) is not None]
    return min(known) if known else 0


def _latest_timestamp(*values: object) -> int:
    """Return the largest valid timestamp, ignoring absent or unrepresentable ones."""
    known = [candidate for value in values if (candidate := _valid_timestamp_ns(value)) is not None]
    return max(known) if known else 0


def _ordered_unique_strings(values: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered


def _metadata_string_values(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [item for item in value.values() if isinstance(item, str) and item]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str) and item]
    return []


def _mapping_owners(instance_ids: object) -> set[str] | None:
    """An explicit empty list permits no bindings. Legacy payloads may lack a list."""
    if not isinstance(instance_ids, list):
        return None
    return {item for item in instance_ids if isinstance(item, str) and item}


def _sanitize_metadata_mapping(value: Any, owners: set[str] | None) -> dict[str, str] | None:
    """Return a clean copy of a ``{instance_id: value}`` mapping, or ``None`` if empty."""
    if not isinstance(value, dict):
        return None
    sanitized = {
        raw_key: raw_item
        for raw_key, raw_item in value.items()
        if isinstance(raw_key, str)
        and raw_key.strip()
        and (owners is None or raw_key in owners)
        and isinstance(raw_item, str)
        and raw_item.strip()
    }
    return sanitized or None


def _metadata_mapping_keys(payload: dict[str, Any]) -> list[str]:
    return [
        key
        for key, value in payload.items()
        if isinstance(key, str) and key.strip() and key not in RUN_METADATA_CORE_KEYS and isinstance(value, dict)
    ]


def _instance_ids_for_merge(payload: dict[str, Any]) -> list[str]:
    """Keep the declared order, including when the list is explicitly empty."""
    raw_ids = payload.get("instance_ids")
    if isinstance(raw_ids, list):
        return _metadata_string_values(raw_ids)
    # Carry legacy bindings into the list we are about to publish. Otherwise
    # the next merge would discard them as unrelated to that list.
    recovered: list[str] = []
    for key in _metadata_mapping_keys(payload):
        mapping = _sanitize_metadata_mapping(payload[key], None)
        if mapping:
            recovered.extend(mapping)
    return recovered


def _attempt_count(payload: dict[str, Any]) -> int:
    for key in ("attempt_count", "instance_count"):
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    instance_ids = payload.get("instance_ids")
    if isinstance(instance_ids, list):
        return len({item for item in instance_ids if isinstance(item, str) and item})
    return 0


def _run_count(payload: dict[str, Any]) -> int:
    count = _safe_int(payload.get("run_count"))
    if count > 0:
        return count
    return 1 if payload else 0


def _safe_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
