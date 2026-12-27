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
from pathlib import Path
from typing import Any

import yaml


def _has_available_home(raw: str) -> bool:
    """Return True if the home directory referenced by a leading '~' is available."""
    seps = ("/", "\\") if os.name == "nt" else ("/",)
    is_current_user = raw == "~" or any(raw.startswith(f"~{sep}") for sep in seps)
    if os.name == "nt":
        if "USERPROFILE" in os.environ:
            return bool(os.environ["USERPROFILE"].strip())
        if "HOMEPATH" in os.environ:
            return bool(os.environ["HOMEPATH"].strip())
        return is_current_user and bool(os.environ.get("HOME", "").strip())
    if is_current_user:
        if "HOME" in os.environ:
            return bool(os.environ["HOME"].strip())
        try:
            import pwd

            return bool(pwd.getpwuid(os.getuid()).pw_dir.strip())
        except (ImportError, KeyError, AttributeError):
            return False
    sep_index = raw.find("/")
    username = raw[1:] if sep_index < 0 else raw[1:sep_index]
    try:
        import pwd

        return bool(pwd.getpwnam(username).pw_dir.strip())
    except (ImportError, KeyError, AttributeError):
        return False


def _expand_user_path(raw: str, label: str) -> str:
    """Validate against NUL bytes and expand a leading ``~`` user prefix."""
    if "\x00" in raw:
        raise ValueError(f"{label} must not contain NUL bytes")
    if not raw.startswith("~"):
        return raw
    if not _has_available_home(raw):
        raise ValueError(
            f"{label} cannot expand '~' in {raw!r}: home directory is unavailable"
        )
    expanded = os.path.expanduser(raw)
    if expanded.startswith("~"):
        home_env = os.environ.get("HOME", "")
        seps = ("/", "\\") if os.name == "nt" else ("/",)
        if (
            os.name == "nt"
            and home_env.strip()
            and (raw == "~" or any(raw.startswith(f"~{sep}") for sep in seps))
        ):
            suffix = raw[2:].lstrip("/\\") if len(raw) > 1 else ""
            return str(Path(home_env) / suffix if suffix else Path(home_env))
        raise ValueError(
            f"{label} cannot expand '~' in {raw!r}: home directory is unavailable"
        )
    return str(Path(expanded))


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
    if "\x00" in raw:
        raise ValueError("Report configuration path must not contain NUL bytes")
    if not raw.strip():
        raise ValueError("Report configuration path must not be empty")
    config_file = Path(_expand_user_path(raw, "Report configuration path"))
    if config_file.is_dir():
        raise ValueError(
            f"Report configuration {config_file} is a directory, expected a YAML file"
        )
    return config_file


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
        try:
            with config_file.open(encoding="utf-8") as handle:
                config = yaml.safe_load(handle)
        except RecursionError as exc:
            raise ValueError(
                f"Report configuration {config_file} is nested too deeply to load"
            ) from exc
        if config is None:
            config = {}
        if not isinstance(config, dict):
            raise ValueError(
                f"Report configuration {config_file} must contain a YAML mapping "
                f"at the root, got {type(config).__name__}"
            )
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
            result[result_key] = value.strip() if isinstance(value, str) else ""
        for key, fallback in (("trace_dir", "traces"), ("tasks_dir", "tasks")):
            value = defaults.get(key)
            if value is not None and not isinstance(value, str):
                raise TypeError(
                    f"Report configuration {config_file}: defaults.{key} must be a "
                    f"string or null, got {type(value).__name__}"
                )
            if isinstance(value, str) and value.strip():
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
    path_override_keys = {"trace_dir", "tasks_dir", "output_dir"}
    normalized_overrides = {}
    for key, value in overrides.items():
        if not value:
            continue
        if isinstance(value, str):
            if key in judge_override_keys:
                value = value.strip()
                if not value:
                    continue
            elif not value.strip():
                continue
            elif key in path_override_keys:
                value = _expand_user_path(value, f"--{key.replace('_', '-')}")
        normalized_overrides[key] = value
    result.update(normalized_overrides)

    for key, directory in (
        ("trace_dir", "traces"),
        ("tasks_dir", "tasks"),
        ("output_dir", "reports"),
    ):
        if key in result and result[key] is None:
            result[key] = str(repository_dir / "claw-eval" / directory)
    return result
