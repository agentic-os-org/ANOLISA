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

"""OpenClaw-specific run artifact metadata."""

from __future__ import annotations

from pathlib import Path

from swe_runner.common.artifact_metadata import ArtifactMetadata


def resolve_optional_path(raw_path: str | None) -> Path | None:
    """Resolve a non-blank metadata path string without mapping empty strings to CWD."""
    normalized = raw_path.strip() if raw_path is not None else ""
    if not normalized or "\x00" in normalized:
        return None
    return Path(normalized)


def _clean_segment(value: str | None) -> str | None:
    """Return a non-blank single path component free of separators or traversal."""
    normalized = value.strip() if value is not None else ""
    if not normalized or normalized in {".", ".."} or any(ch in normalized for ch in ("/", "\\", "\x00")):
        return None
    return normalized


class OpenClawArtifacts(ArtifactMetadata):
    """Metadata emitted by the OpenClaw adapter and consumed by OpenClaw-aware outputs."""

    base_agent_id: str | None = None
    openclaw_profile: str | None = None
    openclaw_profile_dir: str | None = None
    openclaw_config_path: str | None = None
    openclaw_workspace_root: str | None = None
    openclaw_injection_mode: str | None = None
    openclaw_agents_path: str | None = None
    openclaw_returncode: str | None = None
    openclaw_error_log: str | None = None
    openclaw_tokenless_requested: str | None = None
    openclaw_tokenless_evidence_path: str | None = None
    openclaw_tokenless_evidence_strong: str | None = None
    openclaw_tokenless_plugin_loaded: str | None = None
    openclaw_tokenless_hook_seen: str | None = None
    openclaw_tokenless_exec_tool_calls: str | None = None
    openclaw_tokenless_evidence_error: str | None = None
    openclaw_headroom_requested: str | None = None
    openclaw_headroom_evidence_path: str | None = None
    openclaw_headroom_evidence_strong: str | None = None
    openclaw_headroom_plugin_loaded: str | None = None
    openclaw_headroom_context_engine_active: str | None = None
    openclaw_headroom_proxy_traffic_observed: str | None = None
    openclaw_headroom_proxy_compression_observed: str | None = None
    openclaw_headroom_evidence_error: str | None = None

    @property
    def profile_dir_path(self) -> Path | None:
        return resolve_optional_path(self.openclaw_profile_dir)

    @property
    def config_file_path(self) -> Path | None:
        return resolve_optional_path(self.openclaw_config_path)

    @property
    def workspace_root_path(self) -> Path | None:
        return resolve_optional_path(self.openclaw_workspace_root)

    def plugin_extension_dir(self, plugin_id: str) -> Path | None:
        profile_dir, clean_plugin = self.profile_dir_path, _clean_segment(plugin_id)
        return profile_dir / "extensions" / clean_plugin if profile_dir and clean_plugin else None

    def _agent_dir(self, agent_id: str | None) -> Path | None:
        profile_dir, clean_agent = self.profile_dir_path, _clean_segment(agent_id)
        return profile_dir / "agents" / clean_agent if profile_dir and clean_agent else None

    def session_file(self, agent_id: str | None, session_id: str | None) -> Path | None:
        agent_root, clean_session = self._agent_dir(agent_id), _clean_segment(session_id)
        return agent_root / "sessions" / f"{clean_session}.jsonl" if agent_root and clean_session else None

    def trajectory_file(self, agent_id: str | None, session_id: str | None) -> Path | None:
        agent_root, clean_session = self._agent_dir(agent_id), _clean_segment(session_id)
        return agent_root / "sessions" / f"{clean_session}.trajectory.jsonl" if agent_root and clean_session else None

    def agent_sqlite_store(self, agent_id: str | None) -> Path | None:
        agent_root = self._agent_dir(agent_id)
        return agent_root / "agent" / "openclaw-agent.sqlite" if agent_root else None

    def workspace_path(self, *parts: str) -> Path | None:
        workspace_root = self.workspace_root_path
        return workspace_root.joinpath(*parts) if workspace_root else None
