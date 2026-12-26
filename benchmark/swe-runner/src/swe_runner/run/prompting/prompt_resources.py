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
import stat
import unicodedata
from pathlib import Path

from swe_runner.common.dataset_registry import expand_home_path

logger = logging.getLogger(__name__)

SKILL_NAME = "swe-bench-patch-generation"
PACKAGE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SKILLS_DIR = PACKAGE_ROOT / "skills"
BUILTIN_SKILL_PATH = DEFAULT_SKILLS_DIR / SKILL_NAME / "SKILL.md"

# Directory containing per-instance custom prompt overrides.
CUSTOM_PROMPTS_DIR = PACKAGE_ROOT / "prompts"


def _has_control_char(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def _check_existing_dir_entry(entry: Path, target: Path, *, label: str, is_ancestor: bool) -> bool:
    """Return True if *entry* exists as a directory, False if absent, or raise ValueError."""
    lstat_info: os.stat_result | None = None
    try:
        lstat_info = os.lstat(entry)
        info = os.stat(entry) if stat.S_ISLNK(lstat_info.st_mode) else lstat_info
    except FileNotFoundError as exc:
        if lstat_info is None:
            return False
        raise ValueError(f"{label} broken symlink: {entry!r}") from exc
    except NotADirectoryError as exc:
        raise ValueError(f"{label} has a non-directory ancestor: {target!r}") from exc
    except OSError as exc:
        raise ValueError(f"Cannot inspect {label} {entry!r}: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode):
        detail = f"has a non-directory ancestor: {target!r}" if is_ancestor else f"must be a directory: {target!r}"
        raise ValueError(f"{label} {detail}")
    return True


def _validate_existing_directory_path(path: Path, *, label: str) -> None:
    if not _check_existing_dir_entry(path, path, label=label, is_ancestor=False):
        for parent in path.parents:
            if _check_existing_dir_entry(parent, path, label=label, is_ancestor=True):
                return


def _resolve_resource_dir(path: str | Path | None, *, default: Path, label: str) -> Path:
    if path is None:
        return default
    raw = os.fspath(path) if isinstance(path, (str, os.PathLike)) else None
    if not isinstance(raw, str) or not raw.strip() or _has_control_char(raw):
        raise ValueError(f"{label} must be a non-empty path without control characters: {path!r}")
    expanded = expand_home_path(raw)
    _validate_existing_directory_path(expanded, label=label)
    return expanded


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
    return candidate


def validate_instance_id(instance_id: str) -> str:
    """Validate that *instance_id* is non-empty, trimmed, and free of control characters."""
    if (
        not isinstance(instance_id, str)
        or not instance_id
        or not instance_id.strip()
        or instance_id != instance_id.strip()
        or _has_control_char(instance_id)
        or any(part in (".", "..") for part in instance_id.replace("\\", "/").split("/"))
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


def load_custom_prompt(instance_id: str, *, prompts_dir: str | Path | None = None) -> str | None:
    """Load a custom prompt file for the given instance_id, if it exists."""
    prompt_file = resolve_custom_prompt_path(instance_id, prompts_dir)
    if not prompt_file.is_file():
        logger.warning("CUSTOM_PROMPT_UNAVAILABLE instance=%s file=%s", instance_id, prompt_file)
        return None

    try:
        content = prompt_file.read_text(encoding="utf-8-sig").strip()
        if content:
            logger.info("CUSTOM_PROMPT_LOADED instance=%s file=%s size=%d", instance_id, prompt_file, len(content))
            return content
        logger.info("CUSTOM_PROMPT_EMPTY instance=%s file=%s", instance_id, prompt_file)
        return None
    except (OSError, UnicodeError) as exc:
        logger.warning("CUSTOM_PROMPT_LOAD_FAILED instance=%s file=%s error=%s", instance_id, prompt_file, exc)
        return None


def load_required_custom_prompt(instance_id: str, *, prompts_dir: str | Path | None = None) -> str:
    """Load a required per-instance custom prompt."""
    prompt_file = resolve_custom_prompt_path(instance_id, prompts_dir)
    if not prompt_file.is_file():
        raise FileNotFoundError(f"Per-case prompt file not found for {instance_id}: {prompt_file}")

    try:
        content = prompt_file.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError) as exc:
        raise RuntimeError(f"Failed to load per-case prompt for {instance_id}: {prompt_file}") from exc

    if not content:
        raise RuntimeError(f"Per-case prompt file is empty for {instance_id}: {prompt_file}")

    logger.info("CUSTOM_PROMPT_LOADED instance=%s file=%s size=%d", instance_id, prompt_file, len(content))
    return content


def builtin_skill_available(*, skills_dir: str | Path | None = None) -> bool:
    """Return whether a readable, non-empty package-local SWE-bench skill is bundled."""
    skill_path = resolve_builtin_skill_path(skills_dir)
    if not skill_path.is_file():
        return False
    try:
        return bool(skill_path.read_text(encoding="utf-8-sig").strip())
    except (OSError, UnicodeError):
        return False


def load_builtin_skill_text(*, skills_dir: str | Path | None = None) -> str:
    """Load the optional package-local SWE-bench skill text."""
    skill_path = resolve_builtin_skill_path(skills_dir)
    if not skill_path.is_file():
        raise FileNotFoundError(f"SWE-bench skill file is not available: {skill_path}")

    try:
        content = skill_path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError) as exc:
        raise RuntimeError(f"Failed to load SWE-bench skill from {skill_path}") from exc

    if not content:
        raise RuntimeError(f"SWE-bench skill file is empty: {skill_path}")

    return content


def load_optional_builtin_skill_text(*, skills_dir: str | Path | None = None) -> str | None:
    """Load optional package-local SWE-bench skill text, if bundled."""
    skill_path = resolve_builtin_skill_path(skills_dir)
    try:
        return load_builtin_skill_text(skills_dir=skills_dir)
    except (FileNotFoundError, RuntimeError) as exc:
        logger.warning("BUILTIN_SKILL_UNAVAILABLE file=%s error=%s", skill_path, exc)
        return None
