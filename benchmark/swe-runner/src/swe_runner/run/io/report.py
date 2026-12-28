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

"""Aggregated run reports."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from swe_runner.agents.metadata import collect_result_metadata
from swe_runner.common.models import InstanceResult
from swe_runner.common.path_validation import resolve_file_path


class RunReport(BaseModel):
    """Aggregated report produced by a completed run session."""

    succeeded: int
    failed: int
    total: int
    instance_ids: list[str]
    metadata_mappings: dict[str, dict[str, str]] = Field(default_factory=dict)
    metadata_path: Path | None = None
    started_at_ns: int = 0
    ended_at_ns: int = 0
    skipped_existing: int = 0

    model_config = {"arbitrary_types_allowed": True}

    @field_validator("metadata_path", mode="before")
    @classmethod
    def _validate_metadata_path(cls, value: object) -> Path | None:
        if value is None:
            return None
        if not isinstance(value, (str, os.PathLike)):
            raise ValueError(f"metadata_path must be a path, got {type(value).__name__}")
        raw = os.fspath(value)
        if not isinstance(raw, str):
            raise ValueError(f"metadata_path must be a text path, got {type(raw).__name__}")
        return resolve_file_path(raw, label="metadata_path")

    @classmethod
    def from_results(
        cls,
        results: list[InstanceResult],
        *,
        started_at_ns: int,
        ended_at_ns: int,
        metadata_path: Path | str | None = None,
        skipped_existing: int = 0,
    ) -> RunReport:
        """Build a RunReport by aggregating a list of InstanceResults."""
        resolved_metadata_path = cls._validate_metadata_path(metadata_path)
        succeeded = sum(1 for result in results if result.success)
        instance_ids = [result.instance.instance_id for result in results]
        metadata_mappings: dict[str, dict[str, str]] = {}

        for result in results:
            collected_metadata = collect_result_metadata(result.agent_result.metadata)
            for key, value in collected_metadata.run_metadata_mappings.items():
                metadata_mappings.setdefault(key, {})[result.instance.instance_id] = value

        return cls(
            succeeded=succeeded,
            failed=len(results) - succeeded,
            total=len(results),
            instance_ids=instance_ids,
            metadata_mappings=metadata_mappings,
            metadata_path=resolved_metadata_path,
            started_at_ns=started_at_ns,
            ended_at_ns=ended_at_ns,
            skipped_existing=skipped_existing,
        )
