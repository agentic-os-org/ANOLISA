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

from collections.abc import Mapping

from swe_runner.agents.input_manifest import CollectedInputManifest
from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.agents.openclaw.artifacts import OpenClawArtifacts
from swe_runner.run.io.manifest_records import directory_tree_record, file_record, redacted_json_file


def _normalize_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _normalize_optional_path(value: str | None) -> str | None:
    normalized = _normalize_optional_text(value)
    if normalized is None or "\x00" in normalized:
        return None
    return normalized


def collect_openclaw_input_manifest(
    prepared: PreparedAgentRun,
    metadata: Mapping[str, object],
) -> CollectedInputManifest:
    """Collect OpenClaw-specific files and sections for the input manifest."""
    artifacts = OpenClawArtifacts.from_metadata(metadata)
    openclaw_profile = _normalize_optional_text(artifacts.openclaw_profile)
    openclaw_profile_dir = _normalize_optional_path(artifacts.openclaw_profile_dir)
    openclaw_config_path = _normalize_optional_path(artifacts.openclaw_config_path)
    openclaw_workspace_root = _normalize_optional_path(artifacts.openclaw_workspace_root)
    openclaw_injection_mode = _normalize_optional_text(artifacts.openclaw_injection_mode)
    openclaw_agents_path = _normalize_optional_path(artifacts.openclaw_agents_path)

    has_openclaw_metadata = any(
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
                "profile_dir": openclaw_profile_dir,
                "config_path": openclaw_config_path,
                "workspace_root": openclaw_workspace_root,
                "injection_mode": openclaw_injection_mode,
                "config_redacted": redacted_json_file(openclaw_config_path),
            }
        },
    )
