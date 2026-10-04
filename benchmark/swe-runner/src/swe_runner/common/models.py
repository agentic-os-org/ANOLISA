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

"""Core domain and configuration models for SWE-bench runner."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from swe_runner.common.dataset_registry import expand_dataset_subset_home


def _validate_nonblank_text(value: str) -> str:
    if not value.strip() or "\x00" in value:
        raise ValueError("must be a non-empty string without NUL bytes")
    return value


class SWEInstance(BaseModel):
    """Represents a single SWE-bench task instance."""

    instance_id: str
    repo: str
    version: str
    base_commit: str
    problem_statement: str
    patch: str
    test_patch: str
    image_name: str | None = None
    docker_image: str | None = None

    @classmethod
    def from_dataset_row(cls, row: Mapping[str, Any]) -> SWEInstance:
        """Construct SWEInstance from HuggingFace dataset dict."""
        return cls(
            instance_id=row["instance_id"],
            repo=row["repo"],
            version=row["version"],
            base_commit=row["base_commit"],
            problem_statement=row["problem_statement"],
            patch=row["patch"],
            test_patch=row["test_patch"],
            image_name=row.get("image_name"),
            docker_image=row.get("docker_image"),
        )


class Prediction(BaseModel):
    """Output prediction for SWE-bench evaluation."""

    instance_id: str
    model_name_or_path: str
    model_patch: str


class AgentResult(BaseModel):
    """Result from agent invocation."""

    raw_output: str
    patch: str | None
    success: bool
    duration_seconds: float
    error: str | None = None
    metadata: dict[str, str] = Field(default_factory=dict)


class InstanceResult(BaseModel):
    """Combined result for a single instance."""

    instance: SWEInstance
    prediction: Prediction | None
    agent_result: AgentResult
    success: bool


class AgentConfig(BaseModel):
    """Agent configuration."""

    name: str = Field(description="Agent name (e.g., 'cosh', 'openclaw')")
    timeout: int = Field(default=1800, gt=0, description="Timeout in seconds")
    step_limit: int = Field(default=0, ge=0, description="Max steps (0 = unlimited)")
    workers: int = Field(default=1, ge=1, description="Number of parallel workers")
    docker_pull_registry: str | None = Field(
        default=None,
        description="Optional registry host used as the source for docker pull",
    )
    use_skill: bool = Field(
        default=False,
        description="Whether to enable optional SWE-bench skill guidance for the agent",
    )
    skills_dir: Path | None = Field(
        default=None,
        description="Optional directory containing skills laid out as <skill-name>/SKILL.md",
    )
    tokenless: bool = Field(
        default=False,
        description="Whether to enable tokenless/rtk helpers when the selected agent supports them",
    )
    headroom: bool = Field(
        default=False,
        description="Whether to enable the Headroom context engine when the selected agent supports it",
    )
    per_case_prompt: bool = Field(
        default=False,
        description="Whether to enable optional per-instance custom prompt guidance",
    )
    prompts_dir: Path | None = Field(
        default=None,
        description="Optional directory containing per-instance prompt files named by instance_id",
    )
    base_config: Path | None = Field(
        default=None,
        description="Optional agent base configuration file copied into every per-instance profile",
    )
    temperature: float | None = Field(
        default=None,
        ge=0.0,
        le=2.0,
        allow_inf_nan=False,
        description="Sampling temperature override; None keeps the agent harness default",
    )
    seed: int | None = Field(
        default=None,
        description="Sampling seed override; only meaningful once temperature is above zero",
    )

    @model_validator(mode="after")
    def validate_guidance_mode(self) -> AgentConfig:
        if self.use_skill and self.per_case_prompt:
            raise ValueError("use_skill and per_case_prompt are mutually exclusive")
        # Both are context-optimization layers and headroom holds an exclusive
        # OpenClaw slot, so enabling them together would measure neither.
        if self.tokenless and self.headroom:
            raise ValueError("tokenless and headroom are mutually exclusive")
        return self

    @field_validator("skills_dir", "prompts_dir", "base_config")
    @classmethod
    def expand_guidance_home(cls, value: Path | None) -> Path | None:
        return value.expanduser() if value is not None else None


def _parse_slice_range(value: str) -> tuple[int, int | None]:
    parts = value.split(":")
    if len(parts) != 2:
        raise ValueError("slice_range must use start:end syntax (for example, '0:5' or '10:')")
    start_text, end_text = (part.strip() for part in parts)
    try:
        return (int(start_text) if start_text else 0, int(end_text) if end_text else None)
    except ValueError as exc:
        raise ValueError("slice_range bounds must be integers or omitted") from exc


class DatasetConfig(BaseModel):
    """Dataset loading configuration."""

    subset: str = Field(
        default="lite",
        description="SWE-bench subset name (lite/verified/full/multilingual or custom path)",
    )
    split: str = Field(default="dev", description="Dataset split")
    filter_regex: str | None = Field(default=None, description="Regex filter for instance IDs")
    slice_range: str | None = Field(default=None, description="Slice string (e.g., '0:5')")
    instance_ids: list[str] | None = Field(default=None, description="Specific instance IDs to run")

    @field_validator("subset", "split")
    @classmethod
    def validate_nonblank_text(cls, value: str) -> str:
        return _validate_nonblank_text(value)

    @field_validator("subset")
    @classmethod
    def expand_subset_home(cls, value: str) -> str:
        return expand_dataset_subset_home(value)

    @field_validator("slice_range")
    @classmethod
    def validate_slice_range(cls, value: str | None) -> str | None:
        if value is not None:
            _parse_slice_range(value)
        return value

    @field_validator("filter_regex")
    @classmethod
    def validate_filter_regex(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                re.compile(value)
            except re.error as exc:
                raise ValueError(f"Invalid instance filter regular expression: {exc}") from exc
        return value

    def get_slice(self) -> tuple[int, int | None] | None:
        """Parse slice_range string to (start, end) tuple.

        Returns:
            Tuple of (start, end) or None if slice_range is None.

        Examples:
            "0:5" -> (0, 5)
            "10:" -> (10, None)
            ":5" -> (0, 5)
            None -> None
        """
        if self.slice_range is None:
            return None

        return _parse_slice_range(self.slice_range)


class OutputConfig(BaseModel):
    """Output configuration."""

    output_dir: Path = Field(default=Path("./output"), description="Output directory")

    @field_validator("output_dir")
    @classmethod
    def expand_output_home(cls, value: Path) -> Path:
        return value.expanduser()


class EvaluationConfig(BaseModel):
    """Evaluation command and harness option configuration."""

    subset: str = Field(default="lite", description="Dataset alias, custom dataset ID, or dataset path")
    split: str = Field(default="test", description="Dataset split")
    workers: int = Field(default=4, ge=1, description="Number of parallel evaluation workers")
    timeout: int = Field(default=1800, gt=0, description="Evaluation timeout in seconds per instance")
    run_id: str = Field(default="eval", description="Single-component evaluation run identifier")
    cache_level: Literal["none", "base", "env", "instance"] = Field(default="env", description="Docker image cache level")

    @field_validator("subset", "split")
    @classmethod
    def validate_nonblank_text(cls, value: str) -> str:
        return _validate_nonblank_text(value)

    @field_validator("subset")
    @classmethod
    def expand_subset_home(cls, value: str) -> str:
        return expand_dataset_subset_home(value)

    @field_validator("run_id")
    @classmethod
    def validate_run_id(cls, value: str) -> str:
        invalid = (
            not value
            or value != value.strip()
            or "\x00" in value
            or value in (".", "..")
            or "/" in value
            or "\\" in value
        )
        candidate = Path(value) if not invalid else None
        if invalid or candidate is None or candidate.is_absolute() or candidate.name != value or len(candidate.parts) != 1:
            raise ValueError("must be a single path component without separators or surrounding whitespace")
        return value


class Settings(BaseModel):
    """Top-level settings combining all configs."""

    agent: AgentConfig = Field(default_factory=lambda: AgentConfig(name="cosh"))
    dataset: DatasetConfig = Field(default_factory=DatasetConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)
