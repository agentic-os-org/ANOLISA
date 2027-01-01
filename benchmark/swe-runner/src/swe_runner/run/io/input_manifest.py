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

"""Per-instance input manifest generation."""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from swe_runner.agents import PreparedAgentRun
from swe_runner.agents.input_manifest import collect_input_manifest
from swe_runner.common.models import SWEInstance
from swe_runner.common.path_validation import is_link_or_junction, resolve_directory_path, resolve_file_path
from swe_runner.run.io.artifacts import RunArtifacts
from swe_runner.run.io.manifest_records import (
    canonical_json_bytes,
    file_record,
    sha256_bytes,
    sha256_text,
    text_record,
)
from swe_runner.run.prompting.prompt_resources import resolve_builtin_skill_path, resolve_custom_prompt_path
from swe_runner.run.workspace.docker_refs import get_docker_image_name, normalize_image_name
from swe_runner.run.workspace.git import get_git_revision, get_git_status_porcelain

logger = logging.getLogger(__name__)

_INPUT_MANIFESTS_DIR = "input-manifests"
_INPUT_MANIFEST_SCHEMA_VERSION = 1
_CORE_MANIFEST_KEYS = frozenset(
    {
        "schema_version",
        "manifest_path",
        "instance_id",
        "agent_name",
        "dataset",
        "settings",
        "runtime",
        "prompt",
        "files",
        "metadata",
        "runner",
    }
)
_CORE_FILE_KEYS = frozenset({"per_case_prompt", "builtin_skill"})


def _safe_manifest_component(value: str) -> str:
    chars = [char if char.isalnum() or char in "._-" else "-" for char in value]
    safe = "".join(chars).strip("-._")
    return safe or "instance"


_RUNNER_GIT_INFO_CACHE: dict[str, Any] | None = None


def _find_repo_root(start: Path | None = None) -> Path:
    here = (start or Path(__file__)).resolve()
    for candidate in (here, *here.parents):
        if (candidate / ".git").exists():
            return candidate
    return here.parents[min(3, len(here.parents) - 1)]


def _runner_git_info() -> dict[str, Any]:
    global _RUNNER_GIT_INFO_CACHE
    if _RUNNER_GIT_INFO_CACHE is not None:
        return _RUNNER_GIT_INFO_CACHE
    repo_root = _find_repo_root()
    status = get_git_status_porcelain(repo_root, timeout=5)
    commit = get_git_revision(repo_root, timeout=5)
    info = {
        "repo_root": str(repo_root),
        "commit": commit,
        "dirty": bool(status),
        "status_porcelain_sha256": sha256_text(status or ""),
    }
    if commit and status is not None:
        _RUNNER_GIT_INFO_CACHE = info
    return info


def _clear_runner_git_info_cache() -> None:
    global _RUNNER_GIT_INFO_CACHE
    _RUNNER_GIT_INFO_CACHE = None


_runner_git_info.cache_clear = _clear_runner_git_info_cache  # type: ignore[attr-defined]


def _manifest_path(output_dir: Path, instance_id: str) -> Path:
    # The prefix is for display; the full digest carries raw instance identity.
    prefix = _safe_manifest_component(instance_id).encode("utf-8")[:48].decode("utf-8", errors="ignore")
    component = f"instance-{prefix}--{sha256_text(instance_id)}"
    return output_dir / _INPUT_MANIFESTS_DIR / component / "input_manifest.json"


def _manifest_path_ancestors(path: Path) -> tuple[Path, ...]:
    """Return *path* and every lexical ancestor, including the filesystem root."""
    ancestors: list[Path] = []
    current = path
    while True:
        ancestors.append(current)
        if current == current.parent:
            return tuple(ancestors)
        current = current.parent


def _symlink_component(path: Path) -> Path | None:
    """Find a symlink or junction anywhere in a manifest destination path."""
    for component in _manifest_path_ancestors(path):
        try:
            if is_link_or_junction(component):
                return component
        except OSError as exc:
            raise ValueError(f"Cannot inspect input manifest path component: {component}") from exc
    return None


def _validate_manifest_destination(
    output_dir: Path, manifests_root: Path, manifest_path: Path
) -> None:
    """Reject symlinked ancestors before a manifest directory or file is created."""
    for label, target in (
        ("output_dir", output_dir),
        ("input_manifests_dir", manifests_root),
        ("input_manifest_path", manifest_path),
    ):
        symlink = _symlink_component(target)
        if symlink is not None:
            raise ValueError(f"Refusing to write input manifest through symlink path or junction: {symlink}")
        if label == "output_dir":
            resolve_directory_path(target, label=label)
        elif label == "input_manifests_dir":
            resolve_directory_path(target, label=label)
        else:
            resolve_file_path(target, label=label)


def dataset_row_digest(instance: SWEInstance) -> str:
    """Use the same canonical row for the input manifest and the saved result."""
    return sha256_bytes(canonical_json_bytes(instance.model_dump(mode="json")))


def selected_manifest_paths(output_dir: Path, instance_ids: Iterable[str]) -> dict[Path, str]:
    """Identify selected rows by their writer paths, independently of the saved IDs."""
    selected: dict[Path, str] = {}
    for instance_id in instance_ids:
        path = _manifest_path(output_dir, instance_id)
        if path in selected and selected[path] != instance_id:
            raise ValueError(f"Manifest path collision for instance IDs {selected[path]!r} and {instance_id!r}")
        selected[path] = instance_id
    return selected


def build_input_manifest(*, agent_name: str, prepared: PreparedAgentRun, manifest_path: Path) -> dict[str, Any]:
    """Build the input manifest payload for one prepared instance."""
    instance = prepared.instance
    settings = prepared.settings
    agent_settings = settings.agent.model_dump(mode="json")
    dataset_settings = settings.dataset.model_dump(mode="json")
    metadata = dict(prepared.metadata)
    artifacts = RunArtifacts.from_metadata(metadata)
    agent_manifest = collect_input_manifest(prepared, metadata)

    files: dict[str, Any] = {
        "per_case_prompt": file_record(resolve_custom_prompt_path(instance.instance_id, settings.agent.prompts_dir))
        if settings.agent.per_case_prompt
        else {"path": None, "exists": False},
        "builtin_skill": file_record(resolve_builtin_skill_path(settings.agent.skills_dir))
        if settings.agent.use_skill
        else {"path": None, "exists": False},
    }
    for file_key, file_value in sorted(agent_manifest.files.items()):
        if file_key in _CORE_FILE_KEYS:
            logger.warning("INPUT_MANIFEST_RESERVED_FILE_KEY_IGNORED key=%s", file_key)
            continue
        files[file_key] = copy.deepcopy(file_value)

    explicit_image = normalize_image_name(artifacts.docker_image_name or "")
    docker_image_name = explicit_image or get_docker_image_name(instance)

    manifest: dict[str, Any] = {
        "schema_version": _INPUT_MANIFEST_SCHEMA_VERSION,
        "manifest_path": str(manifest_path),
        "instance_id": instance.instance_id,
        "agent_name": agent_name,
        "dataset": {
            "row_sha256": dataset_row_digest(instance),
            # Publish this requirement atomically with the new row. After an interrupted
            # redo, an older result without a digest cannot belong to this manifest.
            "result_requires_row_sha256": True,
            "repo": instance.repo,
            "version": instance.version,
            "base_commit": instance.base_commit,
            "problem_statement": text_record(instance.problem_statement),
            "reference_patch": text_record(instance.patch),
            "reference_test_patch": text_record(instance.test_patch),
        },
        "settings": {
            "agent": agent_settings,
            "dataset": dataset_settings,
        },
        "runtime": {
            "work_dir": str(prepared.work_dir),
            "base_revision": prepared.base_revision,
            "docker_image_name": docker_image_name,
            "timeout": prepared.timeout,
            "max_turns": prepared.max_turns,
        },
        "prompt": text_record(prepared.prompt),
        "files": files,
        "metadata": metadata,
        "runner": copy.deepcopy(_runner_git_info()),
    }
    for section_key, section_value in sorted(agent_manifest.sections.items()):
        if section_key in _CORE_MANIFEST_KEYS:
            logger.warning("INPUT_MANIFEST_RESERVED_SECTION_IGNORED key=%s", section_key)
            continue
        manifest[section_key] = copy.deepcopy(section_value)
    return manifest


def write_input_manifest(output_dir: Path | str, *, agent_name: str, prepared: PreparedAgentRun) -> Path:
    """Write ``input-manifests/<instance_id>/input_manifest.json`` atomically and return its path."""
    resolved_output_dir = resolve_directory_path(output_dir, label="output_dir")
    path = _manifest_path(resolved_output_dir, prepared.instance.instance_id)
    manifests_root = resolved_output_dir / _INPUT_MANIFESTS_DIR
    _validate_manifest_destination(resolved_output_dir, manifests_root, path)
    payload = build_input_manifest(agent_name=agent_name, prepared=prepared, manifest_path=path)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"

    # Collectors may create or replace paths while building their records.
    _validate_manifest_destination(resolved_output_dir, manifests_root, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _validate_manifest_destination(resolved_output_dir, manifests_root, path)
    fd, temporary_path = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary_path)
        raise
    logger.info("INPUT_MANIFEST_WRITE instance=%s file=%s", prepared.instance.instance_id, path)
    return path
