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

import ipaddress
import os
import re
import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from swe_runner.common.dataset_registry import expand_dataset_subset_home, expand_home_path
from swe_runner.common.path_validation import has_control_chars, is_windows_reserved_name


def _path_separators() -> tuple[str, ...]:
    return tuple(sep for sep in (os.sep, os.altsep) if sep)


def _is_directory_syntax(raw: str) -> bool:
    seps = _path_separators()
    return (
        raw in {"~", ".", ".."}
        or raw.endswith(seps)
        or any(raw.endswith((f"{sep}.", f"{sep}..")) for sep in seps)
    )


def _validate_nonblank_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("must be a non-empty string without NUL bytes")
    if has_control_chars(value):
        raise ValueError("must not contain control characters")
    if not value.strip():
        raise ValueError("must be a non-empty string without NUL bytes")
    return value


def _validate_path_field(value: Any, *, allow_none: bool, reject_dir_syntax: bool = False) -> Any:
    if value is None and allow_none:
        return None
    if isinstance(value, (str, os.PathLike)):
        raw = os.fspath(value)
        if isinstance(raw, str):
            if "\x00" in raw:
                raise ValueError("must be a non-empty path without NUL bytes")
            if has_control_chars(raw):
                raise ValueError(f"must not contain control characters: {raw!r}")
            if not raw.strip():
                raise ValueError("must be a non-empty path without NUL bytes")
            if reject_dir_syntax and _is_directory_syntax(raw):
                raise ValueError(f"must be a file path, not a directory path: {raw!r}")
            return expand_home_path(raw)
    return value


_REGISTRY_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
_REPOSITORY_SEGMENT_RE = re.compile(r"^[a-z0-9]+(?:(?:\.|_|__|-+)[a-z0-9]+)*$")


def _is_valid_ascii_port(port: str, *, allow_padding: bool = False) -> bool:
    if allow_padding:
        port = port.lstrip("0")
    return (
        1 <= len(port) <= 5
        and not port.startswith("0")
        and port.isascii()
        and port.isdigit()
        and 1 <= int(port) <= 65535
    )


def _is_valid_registry_host(host: str) -> bool:
    if not host:
        return False
    labels = host.split(".")
    if not all(_REGISTRY_LABEL_RE.fullmatch(label) for label in labels):
        return False
    if len(labels) > 1 and all(label.isdigit() for label in labels):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
    return True


def _is_valid_registry(segment: str, *, allow_padded_port: bool = False) -> bool:
    if not segment:
        return False
    if segment.startswith("["):
        host, sep, rest = segment[1:].partition("]")
        if not sep or not host or "%" in host:
            return False
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return False
        if not rest:
            return True
        return rest.startswith(":") and _is_valid_ascii_port(rest[1:], allow_padding=allow_padded_port)
    if "[" in segment or "]" in segment:
        return False
    if ":" in segment:
        if segment.count(":") != 1:
            return False
        host, port = segment.split(":", 1)
        return _is_valid_registry_host(host) and _is_valid_ascii_port(port, allow_padding=allow_padded_port)
    return _is_valid_registry_host(segment)


def _is_valid_repository_segment(segment: str) -> bool:
    return bool(_REPOSITORY_SEGMENT_RE.fullmatch(segment))


_DOCKER_PULL_REGISTRY_ERROR = (
    "must be a valid Docker pull registry "
    "(explicit registry host[:port] with optional lowercase repository path segments)"
)


def _is_explicit_registry_host(segment: str) -> bool:
    return (segment.lower() == "localhost" or any(ch in segment for ch in ".:[]")) and _is_valid_registry(segment)


def validate_docker_pull_registry(value: str | None) -> str | None:
    """Validate and normalize an optional Docker pull registry override."""
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or any(ch.isspace() or unicodedata.category(ch) == "Cc" for ch in value)
        or "\\" in value
        or "://" in value
        or any(ch in "?#@" for ch in value)
    ):
        raise ValueError(_DOCKER_PULL_REGISTRY_ERROR)
    candidate = value[:-1] if value.endswith("/") else value
    if not candidate:
        raise ValueError(_DOCKER_PULL_REGISTRY_ERROR)
    registry, *repository_segments = candidate.split("/")
    if not _is_explicit_registry_host(registry):
        raise ValueError(_DOCKER_PULL_REGISTRY_ERROR)
    if not all(_is_valid_repository_segment(segment) for segment in repository_segments):
        raise ValueError(_DOCKER_PULL_REGISTRY_ERROR)
    return candidate


def _split_namespace_parts(value: str) -> tuple[str | None, list[str]]:
    segments = value.split("/")
    first = segments[0]
    if (
        first.lower() == "localhost"
        or any(ch in first for ch in ".:[]")
        or any(ch.isupper() for ch in first)
    ):
        return first, segments[1:]
    return None, segments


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
    agent_name: str | None = None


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

    @field_validator("docker_pull_registry")
    @classmethod
    def validate_pull_registry(cls, value: str | None) -> str | None:
        return validate_docker_pull_registry(value)

    @field_validator("skills_dir", "prompts_dir", mode="before")
    @classmethod
    def expand_guidance_home(cls, value: Any) -> Any:
        return _validate_path_field(value, allow_none=True)

    @field_validator("base_config", mode="before")
    @classmethod
    def expand_base_config_home(cls, value: Any) -> Any:
        return _validate_path_field(value, allow_none=True, reject_dir_syntax=True)


_SLICE_BOUND_RE = re.compile(r"[+-]?[0-9]+")


def parse_slice_range(value: str) -> tuple[int, int]:
    """Parse a ``start:end`` slice string into a ``(start, end)`` tuple.

    An empty start means 0 and an empty end means -1 (open ended). Malformed
    values raise ``ValueError`` naming ``slice_range``.
    """
    parts = value.split(":")
    if len(parts) != 2:
        raise ValueError(f"slice_range must use the start:end form, got {value!r}")
    start_str, end_str = parts
    for bound in (start_str, end_str):
        if bound and not _SLICE_BOUND_RE.fullmatch(bound):
            raise ValueError(f"slice_range bounds must be integers, got {value!r}")
    start = int(start_str) if start_str else 0
    end = int(end_str) if end_str else -1
    return (start, end)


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
            parse_slice_range(value)
        return value

    def get_slice(self) -> tuple[int, int] | None:
        """Parse slice_range string to (start, end) tuple.

        Returns:
            Tuple of (start, end) or None if slice_range is None.

        Examples:
            "0:5" -> (0, 5)
            "10:" -> (10, -1)
            ":5" -> (0, 5)
            None -> None
        """
        if self.slice_range is None:
            return None

        return parse_slice_range(self.slice_range)


class OutputConfig(BaseModel):
    """Output configuration."""

    output_dir: Path = Field(default=Path("./output"), description="Output directory")

    @field_validator("output_dir", mode="before")
    @classmethod
    def expand_output_home(cls, value: Any) -> Any:
        return _validate_path_field(value, allow_none=False)


class EvaluationConfig(BaseModel):
    """Evaluation command and harness option configuration."""

    subset: str = Field(default="lite", description="Dataset alias, custom dataset ID, or dataset path")
    split: str = Field(default="test", description="Dataset split")
    workers: int = Field(default=4, ge=1, description="Number of parallel evaluation workers")
    timeout: int = Field(default=1800, gt=0, description="Evaluation timeout in seconds per instance")
    run_id: str = Field(default="eval", description="Single-component evaluation run identifier")
    cache_level: Literal["none", "base", "env", "instance"] = Field(default="env", description="Docker image cache level")
    namespace: str | None = Field(
        default="swebench",
        description="Docker image namespace for evaluation instances; 'none' or None builds locally",
    )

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
            or has_control_chars(value)
            or value in (".", "..")
            or "/" in value
            or "\\" in value
            or value.endswith(".")
            or is_windows_reserved_name(value)
        )
        candidate = Path(value) if not invalid else None
        if invalid or candidate is None or candidate.is_absolute() or candidate.name != value or len(candidate.parts) != 1:
            raise ValueError(
                "must be a single path component without separators, surrounding whitespace, "
                "trailing dots or spaces, or Windows-reserved names"
            )
        return value

    @field_validator("namespace")
    @classmethod
    def validate_namespace(cls, value: str | None) -> str | None:
        if value is None:
            return None
        error_msg = (
            "must be 'none' or a valid Docker image namespace "
            "(optional registry host[:port] and lowercase repository path segments)"
        )
        if (
            not value
            or any(ch.isspace() or unicodedata.category(ch) == "Cc" for ch in value)
            or "\\" in value
            or "://" in value
            or any(ch in "?#@" for ch in value)
        ):
            raise ValueError(error_msg)
        if value.lower() == "none":
            return None
        registry, repository_segments = _split_namespace_parts(value)
        # The harness receives the original namespace. Only pull mirrors need
        # canonical ports for registry detection in docker_refs.
        if registry is not None and not _is_valid_registry(registry, allow_padded_port=True):
            raise ValueError(error_msg)
        if not all(_is_valid_repository_segment(segment) for segment in repository_segments):
            raise ValueError(error_msg)
        return value


class Settings(BaseModel):
    """Top-level settings combining all configs."""

    agent: AgentConfig = Field(default_factory=lambda: AgentConfig(name="cosh"))
    dataset: DatasetConfig = Field(default_factory=DatasetConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)
