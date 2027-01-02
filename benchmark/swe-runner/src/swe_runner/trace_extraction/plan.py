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

"""Trace collection plan resolution and execution."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel

from swe_runner.trace_extraction.analysis import _iter_trace_files
from swe_runner.trace_extraction.helpers import (
    ExtractionError,
    _read_unique_json,
    parse_time_value,
    resolve_trace_io_path,
)
from swe_runner.trace_extraction.sources import TraceSourcePlan, TraceSourceResolveContext, resolve_trace_source_plan

logger = logging.getLogger(__name__)


class TraceCollectionPlan(BaseModel):
    """Resolved plan for collecting traces from OpenClaw JSONL sessions.

    Use ``TraceCollectionPlan.resolve(...)`` to build from raw CLI inputs.
    When ``should_collect`` is False, calling ``collect()`` is a no-op.
    """

    should_collect: bool
    start_ns: int = 0
    end_ns: int = 0
    profiles_root: Path | None = None
    profile_dirs: list[Path] | None = None
    instance_ids: set[str] | None = None
    session_ids: set[str] | None = None
    source_name: str | None = None
    source_plan: Any = None

    model_config = {"arbitrary_types_allowed": True}

    @classmethod
    def resolve(
        cls,
        *,
        start: str | None = None,
        end: str = "now",
        run_metadata_path: str | Path | None = None,
        openclaw_profiles_dir: str | Path | None = None,
    ) -> TraceCollectionPlan:
        """Resolve raw CLI inputs into a validated trace collection plan.

        Raises ExtractionError on invalid input combinations.
        """
        resolved_metadata_path = (
            resolve_trace_io_path(run_metadata_path, label="run_metadata_path", expect_file=True)
            if run_metadata_path is not None
            else None
        )
        resolved_profiles_dir = (
            resolve_trace_io_path(openclaw_profiles_dir, label="openclaw_profiles_dir", expect_dir=True)
            if openclaw_profiles_dir is not None and (start is not None or resolved_metadata_path is not None)
            else None
        )

        metadata = _load_metadata(resolved_metadata_path)
        fallback = bool(resolved_metadata_path and (resolved_metadata_path.parent / "openclaw-profiles").is_dir())
        source_metadata = _sanitize_trace_metadata(metadata, fallback=fallback)

        resolved_start_ns = _resolve_start_ns(start, metadata)
        # Match parse_time_value before deciding whether the recorded end applies.
        if end.strip().lower() == "now":
            end = "now"

        should_collect = resolved_start_ns is not None or resolved_metadata_path is not None
        if not should_collect and end != "now":
            raise ExtractionError("--end requires --start or --run-metadata")
        if not should_collect and openclaw_profiles_dir is not None:
            raise ExtractionError("--openclaw-profiles-dir requires --start or --run-metadata")

        if not should_collect:
            return cls(should_collect=False)

        resolved_end_ns = _resolve_end_ns(end, metadata)

        if resolved_start_ns is None:
            raise ExtractionError("Unable to determine trace window start time")
        raw_end_ns = _metadata_timestamp_ns(metadata, "ended_at_ns") if end == "now" else None
        if raw_end_ns is not None and raw_end_ns < resolved_start_ns:
            raise ExtractionError("Trace window end must be greater than or equal to start")
        if resolved_end_ns < resolved_start_ns:
            raise ExtractionError("Trace window end must be greater than or equal to start")

        source_plan = resolve_trace_source_plan(
            TraceSourceResolveContext(
                start_ns=resolved_start_ns,
                end_ns=resolved_end_ns,
                metadata=source_metadata,
                run_metadata_path=resolved_metadata_path,
                source_options={"openclaw_profiles_dir": resolved_profiles_dir},
            )
        )
        if source_plan is None:
            raise ExtractionError("Unable to resolve a trace source for the requested collection")

        return cls(
            should_collect=True,
            start_ns=resolved_start_ns,
            end_ns=resolved_end_ns,
            profiles_root=getattr(source_plan, "profiles_root", None),
            profile_dirs=getattr(source_plan, "profile_dirs", None),
            instance_ids=getattr(source_plan, "instance_ids", None),
            session_ids=getattr(source_plan, "session_ids", None),
            source_name=source_plan.name,
            source_plan=source_plan,
        )

    def input_files(self, trace_root: Path) -> Iterator[Path]:
        """Yield inputs without collecting sessions or writing numbered traces."""
        if not self.should_collect:
            for _, path in _iter_trace_files(trace_root):
                yield path
            return

        # A registered source can expose its own discovery rules. Collection
        # ignores old numbered traces and exports only the newly recorded set.
        discover = getattr(self.source_plan, "input_files", None)
        if discover is not None:
            yield from discover()

    def collect(self, trace_root: str | Path) -> list[Path] | None:
        """Execute trace collection. Returns None if should_collect is False."""
        resolved_trace_root = resolve_trace_io_path(trace_root, label="trace_root", expect_dir=True)
        if not self.should_collect:
            return None

        if self.source_plan is None:
            raise ExtractionError("Trace collection plan is missing a trace source")
        return cast(TraceSourcePlan, self.source_plan).collect(resolved_trace_root)


def _clean_metadata_text(value: object) -> str | None:
    """Return a trimmed metadata string, ignoring blank or non-printable values."""
    if not isinstance(value, str) or not value.isprintable():
        return None
    return value.strip() or None


def _clean_metadata_ids(raw: object) -> list[str] | None:
    """Keep printable, non-empty instance IDs from metadata."""
    if not isinstance(raw, list):
        return None
    cleaned: list[str] = []
    for item in raw:
        text = _clean_metadata_text(item)
        if text is not None and text not in cleaned:
            cleaned.append(text)
    return cleaned or None


def _clean_metadata_mapping(raw: object) -> dict[str, str] | None:
    """Keep printable, non-empty keys and values from a metadata mapping."""
    if not isinstance(raw, dict):
        return None
    cleaned: dict[str, str] = {}
    for key, value in raw.items():
        clean_key, clean_value = _clean_metadata_text(key), _clean_metadata_text(value)
        if clean_key is None or clean_value is None or clean_key in cleaned:
            continue
        cleaned[clean_key] = clean_value
    return cleaned or None


def _sanitize_trace_metadata(metadata: dict[str, object] | None, *, fallback: bool) -> dict[str, object] | None:
    """Sanitize recorded trace identifiers before source resolution."""
    if metadata is None:
        return None
    sanitized = dict(metadata)
    for field, cleaner in (
        ("instance_ids", _clean_metadata_ids),
        ("session_ids", _clean_metadata_mapping),
    ):
        if field in sanitized:
            cleaned = cleaner(sanitized[field])
            if cleaned is None:
                sanitized.pop(field)
            else:
                sanitized[field] = cleaned
    raw_dirs = sanitized.get("openclaw_profile_dirs")
    cleaned_dirs = _clean_metadata_mapping(raw_dirs)
    if cleaned_dirs is not None:
        sanitized["openclaw_profile_dirs"] = cleaned_dirs
    elif not (isinstance(raw_dirs, dict) and raw_dirs and not fallback):
        sanitized.pop("openclaw_profile_dirs", None)
    return sanitized


def _load_metadata(run_metadata_path: Path | None) -> dict[str, object] | None:
    if run_metadata_path is None:
        return None
    try:
        payload = _read_unique_json(run_metadata_path, kind="run metadata", encoding="utf-8-sig")
    except (OSError, ValueError, RecursionError) as exc:
        raise ExtractionError(f"Failed to load run metadata: {run_metadata_path}") from exc
    if not isinstance(payload, dict):
        raise ExtractionError(f"Run metadata must be a JSON object: {run_metadata_path}")
    return cast(dict[str, object], payload)


def _metadata_timestamp_ns(metadata: dict[str, object] | None, field: str) -> int | None:
    if metadata is None:
        return None
    value = metadata.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ExtractionError(f"Run metadata field {field} must be an integer nanosecond timestamp")
    return value


def _resolve_start_ns(start: str | None, metadata: dict[str, object] | None) -> int | None:
    if start is not None:
        return parse_time_value(start)
    return _metadata_timestamp_ns(metadata, "started_at_ns")


def _resolve_end_ns(end: str, metadata: dict[str, object] | None) -> int:
    if end != "now":
        return parse_time_value(end)
    timestamp_ns = _metadata_timestamp_ns(metadata, "ended_at_ns")
    if timestamp_ns is not None:
        return timestamp_ns + 10_000_000_000
    return parse_time_value("now")
