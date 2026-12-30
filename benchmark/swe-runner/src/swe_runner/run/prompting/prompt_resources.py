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

"""Prompt resource paths and loaders."""

from __future__ import annotations

import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath

from swe_runner.common.path_validation import (
    has_control_chars,
    is_windows_reserved_name,
    resolve_directory_path,
    resolve_file_path,
)

logger = logging.getLogger(__name__)

SKILL_NAME = "swe-bench-patch-generation"
PACKAGE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SKILLS_DIR = PACKAGE_ROOT / "skills"
BUILTIN_SKILL_PATH = DEFAULT_SKILLS_DIR / SKILL_NAME / "SKILL.md"

# Directory containing per-instance custom prompt overrides.
CUSTOM_PROMPTS_DIR = PACKAGE_ROOT / "prompts"


def _resolve_resource_dir(path: str | Path | None, *, default: Path, label: str) -> Path:
    if path is None:
        return default
    if not isinstance(path, (str, os.PathLike)):
        raise ValueError(f"{label} must be a non-empty path without control characters: {path!r}")
    return resolve_directory_path(path, label=label)


def resolve_builtin_skill_path(skills_dir: str | Path | None = None) -> Path:
    """Resolve the skill file path confined inside *skills_dir*."""
    root = _resolve_resource_dir(skills_dir, default=DEFAULT_SKILLS_DIR, label="skills_dir")
    skill_dir, candidate = root / SKILL_NAME, root / SKILL_NAME / "SKILL.md"
    try:
        resolved_root, resolved_dir, resolved_file = root.resolve(), skill_dir.resolve(), candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Cannot resolve skill path for {SKILL_NAME!r}: {exc}") from exc
    if not resolved_dir.is_relative_to(resolved_root) or not resolved_file.is_relative_to(resolved_root) or resolved_file == resolved_root:
        raise ValueError(f"Skill path for {SKILL_NAME!r} escapes skills directory {root}")
    resolve_directory_path(skill_dir, label="skills_dir")
    resolve_file_path(candidate, label="skills_dir")
    return candidate


def validate_instance_id(instance_id: str) -> str:
    """Validate that *instance_id* is a safe relative identifier without traversal or rooted paths."""
    if (
        not isinstance(instance_id, str)
        or has_control_chars(instance_id)
        or not instance_id
        or not instance_id.strip()
        or instance_id != instance_id.strip()
        or "\\" in instance_id
    ):
        raise ValueError(f"Invalid instance_id: {instance_id!r}")
    posix_path = PurePosixPath(instance_id)
    windows_path = PureWindowsPath(instance_id)
    if (
        posix_path.is_absolute()
        or windows_path.is_absolute()
        or bool(windows_path.drive)
        or bool(windows_path.root)
        or any(
            part in ("", ".", "..")
            or not part.strip()
            or part.endswith((".", " "))
            or is_windows_reserved_name(part)
            for part in instance_id.split("/")
        )
    ):
        raise ValueError(f"Invalid instance_id: {instance_id!r}")
    return instance_id


def _validate_single_path_component(instance_id: str) -> str:
    validate_instance_id(instance_id)
    if "/" in instance_id or "\\" in instance_id:
        raise ValueError(f"Invalid instance_id for custom prompt: {instance_id!r}")
    candidate_rel = Path(instance_id)
    if candidate_rel.is_absolute() or candidate_rel.name != instance_id or len(candidate_rel.parts) != 1:
        raise ValueError(f"Invalid instance_id for custom prompt: {instance_id!r}")
    return instance_id


def resolve_custom_prompt_path(instance_id: str, prompts_dir: str | Path | None = None) -> Path:
    """Resolve a per-instance prompt path confined inside *prompts_dir*."""
    clean_id = _validate_single_path_component(instance_id)
    root = _resolve_resource_dir(prompts_dir, default=CUSTOM_PROMPTS_DIR, label="prompts_dir")
    candidate = root / clean_id
    try:
        resolved_root, resolved_candidate = root.resolve(), candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Cannot resolve custom prompt path for {instance_id!r}: {exc}") from exc
    if resolved_candidate.parent != resolved_root:
        raise ValueError(f"Custom prompt path for {instance_id!r} escapes prompts directory {root}")
    resolve_file_path(candidate, label="prompts_dir")
    return candidate


def validate_prompt_resources(
    instance_id: str,
    *,
    use_skill: bool = False,
    skills_dir: str | Path | None = None,
    use_per_case_prompt: bool = False,
    prompts_dir: str | Path | None = None,
) -> None:
    """Validate instance_id, prompt guidance flags, and resource paths before side effects."""
    validate_instance_id(instance_id)
    if use_skill and use_per_case_prompt:
        raise ValueError("use_skill and use_per_case_prompt cannot both be enabled")
    if use_skill:
        resolve_builtin_skill_path(skills_dir)
    elif skills_dir is not None:
        _resolve_resource_dir(skills_dir, default=DEFAULT_SKILLS_DIR, label="skills_dir")
    if use_per_case_prompt:
        resolve_custom_prompt_path(instance_id, prompts_dir)
    elif prompts_dir is not None:
        _resolve_resource_dir(prompts_dir, default=CUSTOM_PROMPTS_DIR, label="prompts_dir")


class _ResourceTextError(RuntimeError):
    """A resource file cannot supply usable guidance."""


def _read_resource_text(path: Path, *, description: str) -> str:
    """Decode a validated file as UTF-8 and trim surrounding whitespace."""
    try:
        content = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise _ResourceTextError(f"Failed to load {description}") from exc
    return content.strip()


def _read_custom_prompt(instance_id: str, prompt_file: Path) -> str:
    return _read_resource_text(prompt_file, description=f"per-case prompt for {instance_id}: {prompt_file}")


def load_custom_prompt(instance_id: str, *, prompts_dir: str | Path | None = None) -> str | None:
    """Load optional guidance, skipping missing, empty or unreadable files."""
    prompt_file = resolve_custom_prompt_path(instance_id, prompts_dir)
    if not prompt_file.is_file():
        logger.warning("CUSTOM_PROMPT_UNAVAILABLE instance=%s file=%s", instance_id, prompt_file)
        return None

    try:
        content = _read_custom_prompt(instance_id, prompt_file)
    except _ResourceTextError as exc:
        logger.warning(
            "CUSTOM_PROMPT_LOAD_FAILED instance=%s file=%s error=%s", instance_id, prompt_file, exc.__cause__ or exc
        )
        return None

    if not content:
        logger.info("CUSTOM_PROMPT_EMPTY instance=%s file=%s", instance_id, prompt_file)
        return None

    logger.info("CUSTOM_PROMPT_LOADED instance=%s file=%s size=%d", instance_id, prompt_file, len(content))
    return content


def load_required_custom_prompt(instance_id: str, *, prompts_dir: str | Path | None = None) -> str:
    """Load a required per-instance custom prompt."""
    prompt_file = resolve_custom_prompt_path(instance_id, prompts_dir)
    if not prompt_file.is_file():
        raise FileNotFoundError(f"Per-case prompt file not found for {instance_id}: {prompt_file}")

    content = _read_custom_prompt(instance_id, prompt_file)
    if not content:
        raise RuntimeError(f"Per-case prompt file is empty for {instance_id}: {prompt_file}")

    logger.info("CUSTOM_PROMPT_LOADED instance=%s file=%s size=%d", instance_id, prompt_file, len(content))
    return content


def builtin_skill_available(*, skills_dir: str | Path | None = None) -> bool:
    """Return whether the skill file exists with non-empty readable text."""
    skill_path = resolve_builtin_skill_path(skills_dir)
    try:
        _load_skill_text(skill_path)
    except (FileNotFoundError, _ResourceTextError):
        return False
    return True


def _load_skill_text(skill_path: Path) -> str:
    """Load skill text shared by availability checks and injection."""
    if not skill_path.is_file():
        raise FileNotFoundError(f"SWE-bench skill file is not available: {skill_path}")

    content = _read_resource_text(skill_path, description=f"SWE-bench skill from {skill_path}")
    if not content:
        raise _ResourceTextError(f"SWE-bench skill file is empty: {skill_path}")

    return content


def load_builtin_skill_text(*, skills_dir: str | Path | None = None) -> str:
    """Load required skill text or report why it is unavailable."""
    return _load_skill_text(resolve_builtin_skill_path(skills_dir))


def load_optional_builtin_skill_text(*, skills_dir: str | Path | None = None) -> str | None:
    """Load optional package-local SWE-bench skill text, if bundled."""
    skill_path = resolve_builtin_skill_path(skills_dir)
    try:
        return _load_skill_text(skill_path)
    except (FileNotFoundError, _ResourceTextError) as exc:
        logger.warning("BUILTIN_SKILL_UNAVAILABLE file=%s error=%s", skill_path, exc)
        return None
