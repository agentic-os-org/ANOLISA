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
from swe_runner.agents.openclaw.artifacts import OpenClawArtifacts, _has_control_char, resolve_optional_path
from swe_runner.run.io.manifest_records import directory_tree_record, file_record, redacted_json_file


def _normalize_text(value: str | None) -> str | None:
    if value is None:
        return None
    if _has_control_char(value):
        return None
    stripped = value.strip()
    if not stripped or "\x00" in stripped:
        return None
    return stripped


def collect_openclaw_input_manifest(
    prepared: PreparedAgentRun,
    metadata: Mapping[str, object],
) -> CollectedInputManifest:
    """Collect OpenClaw-specific files and sections for the input manifest."""
    artifacts = OpenClawArtifacts.from_metadata(metadata)
    openclaw_profile = _normalize_text(artifacts.openclaw_profile)
    openclaw_injection_mode = _normalize_text(artifacts.openclaw_injection_mode)
    openclaw_profile_dir = resolve_optional_path(artifacts.openclaw_profile_dir)
    openclaw_config_path = resolve_optional_path(artifacts.openclaw_config_path)
    openclaw_workspace_root = resolve_optional_path(artifacts.openclaw_workspace_root)
    openclaw_agents_path = resolve_optional_path(artifacts.openclaw_agents_path)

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
                "profile_dir": str(openclaw_profile_dir) if openclaw_profile_dir is not None else None,
                "config_path": str(openclaw_config_path) if openclaw_config_path is not None else None,
                "workspace_root": str(openclaw_workspace_root) if openclaw_workspace_root is not None else None,
                "injection_mode": openclaw_injection_mode,
                "config_redacted": redacted_json_file(openclaw_config_path),
            }
        },
    )
