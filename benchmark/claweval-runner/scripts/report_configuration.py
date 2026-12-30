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

"""Model-runtime-independent settings policy for standalone report tools."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import yaml

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from credential_validation import clean_credential  # noqa: E402
from task_paths import (  # noqa: E402
    expand_script_path,
    has_control_chars,
    validate_file_target,
)


class _ReportConfigError(ValueError):
    pass


def _mapping_key_entry(loader: yaml.SafeLoader, key_node, deep, first_lines: dict[str, int]) -> tuple[str, int]:
    key = loader.construct_object(key_node, deep=deep)
    line = key_node.start_mark.line + 1
    if not isinstance(key, str):
        raise _ReportConfigError(
            f"Mapping keys must be strings, got {type(key).__name__} at line {line}"
        )
    if key in first_lines:
        raise _ReportConfigError(
            f"Duplicate key {key!r} at line {line} (first defined at line {first_lines[key]})"
        )
    return key, line


def _merge_key_line(key_node, previous_line: int | None) -> int:
    line = key_node.start_mark.line + 1
    if previous_line is not None:
        raise _ReportConfigError(
            f"Duplicate merge key at line {line} (first defined at line {previous_line})"
        )
    return line


class _UniqueKeyLoader(yaml.SafeLoader):
    def construct_object(self, node, deep=False):
        try:
            return super().construct_object(node, deep=deep)
        except (KeyError, ValueError, IndexError, AttributeError) as exc:
            # PyYAML's bool, number and timestamp constructors can raise
            # built-in exceptions for malformed explicitly tagged scalars.
            if not isinstance(node, yaml.ScalarNode):
                raise
            raise _ReportConfigError(
                f"Invalid YAML scalar at line {node.start_mark.line + 1}"
            ) from exc

    def _validate_merge_node(self, node, deep, seen):
        if isinstance(node, yaml.MappingNode):
            self._validate_mapping_node(node, deep, seen)
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                self._validate_merge_node(item, deep, seen)

    def _validate_mapping_node(self, node, deep, seen):
        validated = getattr(self, "_validated_mapping_ids", None)
        if validated is None:
            validated = set()
            self._validated_mapping_ids = validated
        if id(node) in validated:
            return
        validated.add(id(node))
        first_lines: dict[str, int] = {}
        merge_line: int | None = None
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                merge_line = _merge_key_line(key_node, merge_line)
                self._validate_merge_node(value_node, deep, seen)
                continue
            key, line = _mapping_key_entry(self, key_node, deep, first_lines)
            first_lines[key] = line

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None, None, f"expected a mapping node, but found {node.id}", node.start_mark
            )
        self._validate_mapping_node(node, deep, set())
        self.flatten_mapping(node)
        return super().construct_mapping(node, deep=deep)


def _expand_user_path(raw: str, label: str) -> str:
    """Validate control characters and expand a leading ``~`` user prefix."""
    expanded = expand_script_path(raw, label=label, anchor_relative_tilde=False)
    return str(expanded) if raw.startswith("~") else raw


def _resolve_config_file(config_path: str | os.PathLike[str]) -> Path:
    """Validate and resolve an explicit report configuration file path."""
    if not isinstance(config_path, (str, os.PathLike)):
        raise TypeError(
            f"Report configuration path must be a path or None, "
            f"got {type(config_path).__name__}"
        )
    raw = os.fspath(config_path)
    if not isinstance(raw, str):
        raise TypeError(
            f"Report configuration path must be a string path, got {type(raw).__name__}"
        )
    config_file = expand_script_path(
        raw, label="Report configuration path", anchor_relative_tilde=True
    )
    try:
        return validate_file_target(
            config_file, label=f"Report configuration {config_file}", raw=raw, must_exist=False
        )
    except (IsADirectoryError, NotADirectoryError) as exc:
        raise ValueError(str(exc)) from exc


def _load_config_mapping(config_file: Path) -> dict[str, Any]:
    try:
        with config_file.open(encoding="utf-8") as handle:
            config = yaml.load(handle, Loader=_UniqueKeyLoader)
    except _ReportConfigError as exc:
        raise ValueError(f"Invalid report configuration {config_file}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ValueError(f"Invalid report configuration {config_file}: invalid UTF-8") from exc
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ValueError(
            f"Invalid report configuration {config_file}: invalid YAML{location}"
        ) from exc
    except RecursionError as exc:
        raise ValueError(f"Report configuration {config_file} is nested too deeply to load") from exc
    if config is None:
        return {}
    if not isinstance(config, dict):
        raise ValueError(
            f"Report configuration {config_file} must contain a YAML mapping "
            f"at the root, got {type(config).__name__}"
        )
    return config


def _mapping_section(
    config: dict[str, Any], name: str, config_file: Path
) -> dict[str, Any]:
    """Return an optional mapping section, treating null as absent."""
    value = config.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TypeError(
            f"Report configuration {config_file}: {name} must be a mapping, "
            f"got {type(value).__name__}"
        )
    return value


def resolve_report_configuration(
    config_path: str | None,
    *,
    repository_dir: Path,
    trace_dir: str | None = None,
    tasks_dir: str | None = None,
    judge_model: str | None = None,
    judge_base_url: str | None = None,
    judge_api_key: str | None = None,
    output_dir: str | None = None,
    include_output_dir: bool = False,
) -> dict[str, Any]:
    """Resolve report settings with explicit values taking precedence over YAML.

    Include an output directory only for the detail reporter. Keep command-line
    namespaces and model-client construction outside this shared policy.
    """
    result: dict[str, Any] = {"trace_dir": None, "tasks_dir": None}
    if include_output_dir:
        result["output_dir"] = None
    result.update(judge_api_key="", judge_base_url="", judge_model_id="")

    if config_path is not None:
        config_file = _resolve_config_file(config_path)
        config = _load_config_mapping(config_file)
        judge = _mapping_section(config, "judge", config_file)
        defaults = _mapping_section(config, "defaults", config_file)
        for judge_key, result_key in (
            ("api_key", "judge_api_key"),
            ("base_url", "judge_base_url"),
            ("model_id", "judge_model_id"),
        ):
            value = judge.get(judge_key)
            if value is not None and not isinstance(value, str):
                raise TypeError(
                    f"Report configuration {config_file}: judge.{judge_key} must be a "
                    f"string or null, got {type(value).__name__}"
                )
            result[result_key] = clean_credential(
                f"Report configuration {config_file}: judge.{judge_key}", value
            )
        for key, fallback in (("trace_dir", "traces"), ("tasks_dir", "tasks")):
            value = defaults.get(key)
            if value is not None and not isinstance(value, str):
                raise TypeError(
                    f"Report configuration {config_file}: defaults.{key} must be a "
                    f"string or null, got {type(value).__name__}"
                )
            if isinstance(value, str) and (
                has_control_chars(value) or value.strip(" ")
            ):
                expanded = Path(
                    _expand_user_path(
                        value, f"Report configuration {config_file}: defaults.{key}"
                    )
                )
                result[key] = str(
                    expanded if expanded.is_absolute() else config_file.parent / expanded
                )
            else:
                result[key] = str(config_file.parent / fallback)
        if include_output_dir:
            result["output_dir"] = str(config_file.parent / "reports")

    overrides = {
        "trace_dir": trace_dir,
        "tasks_dir": tasks_dir,
        "judge_model_id": judge_model,
        "judge_base_url": judge_base_url,
        "judge_api_key": judge_api_key,
    }
    if include_output_dir:
        overrides["output_dir"] = output_dir
    judge_override_keys = {"judge_model_id", "judge_base_url", "judge_api_key"}
    for key, value in overrides.items():
        if value is None:
            continue
        name = "judge_model" if key == "judge_model_id" else key
        if not isinstance(value, str):
            raise TypeError(
                f"Report override {name} must be a string or None, "
                f"got {type(value).__name__}"
            )
        if key in judge_override_keys:
            value = clean_credential(f"--{name.replace('_', '-')}", value)
            if not value:
                continue
        else:
            if not has_control_chars(value) and not value.strip(" "):
                continue
            value = _expand_user_path(value, f"--{key.replace('_', '-')}")
        result[key] = value

    for key, directory in (
        ("trace_dir", "traces"),
        ("tasks_dir", "tasks"),
        ("output_dir", "reports"),
    ):
        if key in result and result[key] is None:
            result[key] = str(repository_dir / "claw-eval" / directory)
    return result
