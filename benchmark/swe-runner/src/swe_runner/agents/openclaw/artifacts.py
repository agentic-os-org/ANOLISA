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

import unicodedata
from pathlib import Path

from swe_runner.common.artifact_metadata import ArtifactMetadata

_MAX_SEGMENT_BYTES = 255
_MAX_FILENAME_BYTES = 255


def _has_control_char(value: str) -> bool:
    """Return True when *value* contains a control or invisible format character."""
    return any(unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} for ch in value)


def resolve_optional_path(raw_path: str | None) -> Path | None:
    """Resolve a non-blank metadata path string without mapping empty strings to CWD."""
    if raw_path is not None and _has_control_char(raw_path):
        return None
    normalized = raw_path.strip() if raw_path is not None else ""
    if not normalized or _has_control_char(normalized):
        return None
    return Path(normalized)


def _clean_segment(value: str | None) -> str | None:
    """Return a non-blank single path component free of separators or traversal."""
    if value is not None and _has_control_char(value):
        return None
    normalized = value.strip() if value is not None else ""
    if not normalized or normalized in {".", ".."}:
        return None
    if any(ch in normalized for ch in ("/", "\\", ":")):
        return None
    if _has_control_char(normalized):
        return None
    if len(normalized.encode("utf-8")) > _MAX_SEGMENT_BYTES:
        return None
    return normalized


def _clean_session_filename(session_id: str | None, suffix: str) -> str | None:
    """Return a bounded session filename, or None when the segment is unsafe."""
    clean_session = _clean_segment(session_id)
    if clean_session is None:
        return None
    filename = f"{clean_session}{suffix}"
    if len(filename.encode("utf-8")) > _MAX_FILENAME_BYTES:
        return None
    return filename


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
        agent_root, filename = self._agent_dir(agent_id), _clean_session_filename(session_id, ".jsonl")
        return agent_root / "sessions" / filename if agent_root and filename else None

    def trajectory_file(self, agent_id: str | None, session_id: str | None) -> Path | None:
        agent_root, filename = self._agent_dir(agent_id), _clean_session_filename(session_id, ".trajectory.jsonl")
        return agent_root / "sessions" / filename if agent_root and filename else None

    def agent_sqlite_store(self, agent_id: str | None) -> Path | None:
        agent_root = self._agent_dir(agent_id)
        return agent_root / "agent" / "openclaw-agent.sqlite" if agent_root else None

    def workspace_path(self, *parts: str) -> Path | None:
        workspace_root = self.workspace_root_path
        if workspace_root is None:
            return None
        cleaned: list[str] = []
        for part in parts:
            clean_part = _clean_segment(part)
            if clean_part is None:
                return None
            cleaned.append(clean_part)
        return workspace_root.joinpath(*cleaned)
