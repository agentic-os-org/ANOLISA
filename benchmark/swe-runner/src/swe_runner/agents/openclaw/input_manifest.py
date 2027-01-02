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

"""OpenClaw input manifest collector registration."""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from pathlib import Path

from swe_runner.agents.input_manifest import CollectedInputManifest
from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.agents.openclaw.artifacts import OpenClawArtifacts, resolve_optional_path
from swe_runner.run.io.manifest_records import directory_tree_record, file_record, redacted_json_file

_FORBIDDEN_CHAR_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _has_forbidden_chars(value: str) -> bool:
    """Return True when *value* contains control, format, line, or paragraph characters."""
    for char in value:
        if unicodedata.category(char) in _FORBIDDEN_CHAR_CATEGORIES:
            return True
    return False


def _normalize_text(value: str | None) -> str | None:
    if not isinstance(value, str) or _has_forbidden_chars(value):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return stripped


def _normalize_path(value: str | None) -> Path | None:
    if not isinstance(value, str) or _has_forbidden_chars(value):
        return None
    return resolve_optional_path(value)


def _normalize_fields(
    artifacts: OpenClawArtifacts,
) -> tuple[str | None, str | None, Path | None, Path | None, Path | None, Path | None]:
    return (
        _normalize_text(artifacts.openclaw_profile),
        _normalize_text(artifacts.openclaw_injection_mode),
        _normalize_path(artifacts.openclaw_profile_dir),
        _normalize_path(artifacts.openclaw_config_path),
        _normalize_path(artifacts.openclaw_workspace_root),
        _normalize_path(artifacts.openclaw_agents_path),
    )


def _has_openclaw_metadata(values: tuple[object, ...]) -> bool:
    for value in values:
        if value:
            return True
    return False


def collect_openclaw_input_manifest(
    prepared: PreparedAgentRun,
    metadata: Mapping[str, object],
) -> CollectedInputManifest:
    """Collect OpenClaw-specific files and sections for the input manifest."""
    artifacts = OpenClawArtifacts.from_metadata(metadata)
    (
        openclaw_profile,
        openclaw_injection_mode,
        openclaw_profile_dir,
        openclaw_config_path,
        openclaw_workspace_root,
        openclaw_agents_path,
    ) = _normalize_fields(artifacts)

    has_openclaw_metadata = _has_openclaw_metadata(
        (
            openclaw_profile,
            openclaw_profile_dir,
            openclaw_config_path,
            openclaw_workspace_root,
            openclaw_injection_mode,
            openclaw_agents_path,
        )
    )
    if prepared.settings.agent.name != "openclaw" and not has_openclaw_metadata:
        return CollectedInputManifest()

    return CollectedInputManifest(
        files={
            "openclaw_agents": file_record(openclaw_agents_path),
            "openclaw_config": file_record(openclaw_config_path),
            "openclaw_profile_dir": directory_tree_record(openclaw_profile_dir),
        },
        sections={
            "openclaw": {
                "profile": openclaw_profile,
                "profile_dir": str(openclaw_profile_dir) if openclaw_profile_dir is not None else None,
                "config_path": str(openclaw_config_path) if openclaw_config_path is not None else None,
                "workspace_root": str(openclaw_workspace_root) if openclaw_workspace_root is not None else None,
                "injection_mode": openclaw_injection_mode,
                "config_redacted": redacted_json_file(openclaw_config_path),
            }
        },
    )
