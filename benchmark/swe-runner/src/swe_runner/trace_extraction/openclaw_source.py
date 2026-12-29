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

"""OpenClaw JSONL trace source resolution and execution."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from pathlib import Path

from swe_runner.agents.openclaw.identifiers import safe_session_component
from swe_runner.trace_extraction.helpers import ExtractionError, resolve_trace_io_path
from swe_runner.trace_extraction.recording import record_openclaw_jsonl_traces_in_window
from swe_runner.trace_extraction.sources import (
    TraceSourcePlan,
    TraceSourceResolveContext,
    register_trace_source_resolver,
)


@dataclass(frozen=True)
class OpenClawJsonlTraceSourcePlan:
    """Executable trace source plan for OpenClaw JSONL session files."""

    start_ns: int
    end_ns: int
    profiles_root: Path | None = None
    profile_dirs: list[Path] | None = None
    instance_ids: set[str] | None = None
    session_ids: set[str] | None = None
    name: str = "openclaw_jsonl"
    session_instances: dict[str, str] | None = None

    def collect(self, trace_root: Path | str) -> list[Path]:
        """Record OpenClaw JSONL traces into runner trace JSON files."""
        resolved_trace_root = resolve_trace_io_path(trace_root, label="trace_root", expect_dir=True)
        profiles_root = (
            resolve_trace_io_path(self.profiles_root, label="profiles_root", expect_dir=True)
            if self.profiles_root is not None
            else None
        )
        profile_dirs = (
            [resolve_trace_io_path(path, label="profile_dirs", expect_dir=True) for path in self.profile_dirs]
            if self.profile_dirs is not None
            else None
        )
        return record_openclaw_jsonl_traces_in_window(
            start_ns=self.start_ns,
            end_ns=self.end_ns,
            profiles_root=profiles_root,
            profile_dirs=profile_dirs,
            trace_root=resolved_trace_root,
            instance_ids=self.instance_ids,
            session_ids=self.session_ids,
            session_instances=self.session_instances,
        )


def resolve_openclaw_jsonl_trace_source(context: TraceSourceResolveContext) -> TraceSourcePlan | None:
    """Resolve an OpenClaw JSONL trace source plan from CLI/run metadata inputs."""
    metadata = context.metadata
    instance_ids = _resolve_instance_ids(metadata)
    session_instances = _resolve_session_instances(metadata)

    if context.run_metadata_path is not None and not session_instances:
        raise ExtractionError("OpenClaw JSONL trace collection from run metadata requires session_ids")

    explicit_profiles_root = _explicit_profiles_root(context)
    profiles_root = _resolve_profiles_root(context)
    # Explicit --openclaw-profiles-dir overrides recorded per-profile paths;
    # otherwise non-empty profile_dirs suppresses root discovery in the collector.
    profile_dirs = (
        None
        if explicit_profiles_root is not None
        else _resolve_profile_dirs(metadata, profiles_root, session_instances)
    )

    return OpenClawJsonlTraceSourcePlan(
        start_ns=context.start_ns,
        end_ns=context.end_ns,
        profiles_root=profiles_root,
        profile_dirs=profile_dirs,
        instance_ids=instance_ids,
        session_ids=set(session_instances) if session_instances else None,
        session_instances=session_instances,
    )


def _explicit_profiles_root(context: TraceSourceResolveContext) -> Path | None:
    raw_profiles_root = context.source_options.get("openclaw_profiles_dir")
    if isinstance(raw_profiles_root, (str, Path)):
        return resolve_trace_io_path(raw_profiles_root, label="--openclaw-profiles-dir", expect_dir=True)
    return None


def _valid_metadata_string(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    if any(unicodedata.category(char) == "Cc" for char in value):
        return None
    return value


def _metadata_identifier(value: object) -> str | None:
    text = _valid_metadata_string(value)
    return text.strip() if text is not None else None


def _resolve_profiles_root(context: TraceSourceResolveContext) -> Path | None:
    profiles_root = _explicit_profiles_root(context)
    if profiles_root is None and context.run_metadata_path is not None:
        resolved_metadata_path = resolve_trace_io_path(
            context.run_metadata_path, label="run_metadata_path", expect_file=True
        )
        profiles_root = resolve_trace_io_path(
            resolved_metadata_path.parent / "openclaw-profiles", label="profiles_root", expect_dir=True
        )
    return profiles_root


def _resolve_instance_ids(metadata: dict[str, object] | None) -> set[str] | None:
    if metadata is None:
        return None
    raw = metadata.get("instance_ids")
    if not isinstance(raw, list):
        return None
    ids = {identifier for item in raw if (identifier := _metadata_identifier(item)) is not None}
    return ids or None


def _resolve_session_instances(metadata: dict[str, object] | None) -> dict[str, str] | None:
    if metadata is None:
        return None
    raw = metadata.get("session_ids")
    if not isinstance(raw, dict):
        return None
    instances: dict[str, str] = {}
    seen_instances: set[str] = set()
    for raw_instance, raw_session in raw.items():
        instance = _metadata_identifier(raw_instance)
        session = _metadata_identifier(raw_session)
        if instance is None or session is None:
            continue
        if session in instances:
            raise ExtractionError(f"OpenClaw session {session!r} belongs to multiple instances in run metadata")
        if instance in seen_instances:
            raise ExtractionError(f"Duplicate OpenClaw instance {instance!r} in normalized session_ids")
        instances[session] = instance
        seen_instances.add(instance)
    return instances or None


def _resolve_profile_dirs(
    metadata: dict[str, object] | None,
    profiles_root: Path | None,
    session_instances: dict[str, str] | None,
) -> list[Path] | None:
    if metadata is None:
        return None
    raw = metadata.get("openclaw_profile_dirs")
    if not isinstance(raw, dict):
        return None
    paths: dict[str, Path] = {}
    for raw_key, raw_value in raw.items():
        key = _metadata_identifier(raw_key)
        value = _valid_metadata_string(raw_value)
        if key is None or value is None:
            continue
        if key in paths:
            raise ExtractionError(f"Duplicate OpenClaw profile mapping for {key!r} in normalized openclaw_profile_dirs")
        paths[key] = resolve_trace_io_path(value, label=f"openclaw_profile_dirs[{key!r}]", expect_dir=True)
    if not paths:
        return None
    # Explicit directories suppress root discovery in the recorder. After a
    # redo, a sibling case can still have a directory while the new attempt
    # supplies only its session ID. Look in that case's run-local profile.
    if profiles_root is not None and session_instances:
        for case in session_instances.values():
            if case not in paths:
                paths[case] = profiles_root / safe_session_component(case)
    return list(dict.fromkeys(paths.values()))


register_trace_source_resolver(resolve_openclaw_jsonl_trace_source)
