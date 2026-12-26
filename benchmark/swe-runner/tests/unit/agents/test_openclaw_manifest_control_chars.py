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

"""Regression tests for control characters in OpenClaw manifest metadata (#16618)."""

from __future__ import annotations

from pathlib import Path

import pytest

from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.agents.metadata import collect_result_metadata
from swe_runner.agents.openclaw.artifacts import OpenClawArtifacts, resolve_optional_path
from swe_runner.agents.openclaw.input_manifest import _normalize_text, collect_openclaw_input_manifest
from swe_runner.common.models import AgentConfig, Settings, SWEInstance

UNSAFE_TEXT_VALUES = [
    "prof\nile",
    "  prof-1\t",
    "prof\r",
    "prof\x1b",
    "prof\x7f",
    "a\x85b",
    "a\u2028b",
    "a\u2029b",
    "a\u200bb",
    "\ufeffprof",
    "a\u202eb",
    "prof\x01",
]


def _make_prepared(
    tmp_path: Path,
    *,
    agent_name: str,
    metadata: dict[str, object],
) -> PreparedAgentRun:
    return PreparedAgentRun(
        instance=SWEInstance(
            instance_id="django__django-42",
            repo="django/django",
            version="4.2",
            base_commit="deadbeef",
            problem_statement="Fix manifest metadata",
            patch="gold",
            test_patch="tests",
        ),
        settings=Settings(
            agent=AgentConfig(name=agent_name, timeout=600, step_limit=0, workers=1),
            output={"output_dir": tmp_path / "run"},
        ),
        work_dir=tmp_path / "repo",
        prompt="Solve",
        timeout=600,
        max_turns=0,
        base_revision="deadbeef",
        metadata=metadata,
    )


@pytest.mark.parametrize("value", UNSAFE_TEXT_VALUES)
def test_normalize_text_rejects_control_format_and_separator_characters(value: str) -> None:
    assert _normalize_text(value) is None


def test_normalize_text_keeps_clean_text_and_trims_spaces() -> None:
    assert _normalize_text(None) is None
    assert _normalize_text("") is None
    assert _normalize_text("   ") is None
    assert _normalize_text("  prof-1  ") == "prof-1"
    assert _normalize_text("copy") == "copy"


@pytest.mark.parametrize("value", UNSAFE_TEXT_VALUES)
def test_resolve_optional_path_rejects_control_characters_before_trimming(value: str) -> None:
    assert resolve_optional_path(value) is None


def test_resolve_optional_path_keeps_clean_and_space_padded_paths(tmp_path: Path) -> None:
    valid = tmp_path / "profile"
    assert resolve_optional_path(None) is None
    assert resolve_optional_path("   ") is None
    assert resolve_optional_path(f"  {valid}  ") == valid
    assert resolve_optional_path(str(valid)) == valid


@pytest.mark.parametrize("value", UNSAFE_TEXT_VALUES)
def test_clean_segment_rejects_control_characters_before_trimming(tmp_path: Path, value: str) -> None:
    artifacts = OpenClawArtifacts.from_metadata(
        {
            "openclaw_profile_dir": str(tmp_path / "profile"),
            "openclaw_workspace_root": str(tmp_path / "workspace"),
        }
    )
    assert artifacts.plugin_extension_dir(value) is None
    assert artifacts.session_file("case-1", value) is None
    assert artifacts.workspace_path(".runner", value) is None


def test_clean_segment_keeps_valid_segments(tmp_path: Path) -> None:
    artifacts = OpenClawArtifacts.from_metadata({"openclaw_profile_dir": str(tmp_path / "profile")})
    assert artifacts.plugin_extension_dir("headroom") == tmp_path / "profile/extensions/headroom"
    assert artifacts.session_file("case-1", "sess-1") == (
        tmp_path / "profile/agents/case-1/sessions/sess-1.jsonl"
    )


@pytest.mark.parametrize("value", ["\x01", "\u202e", "\ufeff", " \t ", "\u200b"])
def test_non_openclaw_control_only_profile_does_not_emit_section(tmp_path: Path, value: str) -> None:
    prepared = _make_prepared(tmp_path, agent_name="cosh", metadata={"openclaw_profile": value})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.files == {}
    assert collected.sections == {}


def test_openclaw_manifest_rejects_control_characters_in_metadata_fields(tmp_path: Path) -> None:
    prepared = _make_prepared(
        tmp_path,
        agent_name="openclaw",
        metadata={
            "openclaw_profile": "prof\nile",
            "openclaw_injection_mode": "mode\x01",
            "openclaw_profile_dir": "  profile-dir\t",
            "openclaw_config_path": "cfg\n.json",
            "openclaw_workspace_root": "ws\u202e",
            "openclaw_agents_path": "agents\x85",
        },
    )
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.files == {
        "openclaw_agents": {"path": None, "exists": False},
        "openclaw_config": {"path": None, "exists": False},
        "openclaw_profile_dir": {"path": None, "exists": False},
    }
    assert collected.sections == {
        "openclaw": {
            "profile": None,
            "profile_dir": None,
            "config_path": None,
            "workspace_root": None,
            "injection_mode": None,
            "config_redacted": None,
        }
    }


def test_openclaw_manifest_keeps_clean_metadata_fields(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    prepared = _make_prepared(
        tmp_path,
        agent_name="openclaw",
        metadata={
            "openclaw_profile": "  prof-1  ",
            "openclaw_injection_mode": "copy",
            "openclaw_profile_dir": f"  {profile_dir}  ",
        },
    )
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.files["openclaw_profile_dir"]["path"] == str(profile_dir)
    assert collected.sections["openclaw"]["profile"] == "prof-1"
    assert collected.sections["openclaw"]["injection_mode"] == "copy"
    assert collected.sections["openclaw"]["profile_dir"] == str(profile_dir)


@pytest.mark.parametrize("value", UNSAFE_TEXT_VALUES)
def test_collect_openclaw_metadata_rejects_control_characters_in_profile_dir(value: str) -> None:
    collected = collect_result_metadata({"openclaw_profile_dir": value})
    assert "openclaw_profile_dirs" not in collected.run_metadata_mappings


def test_collect_openclaw_metadata_keeps_clean_profile_dir() -> None:
    collected = collect_result_metadata({"openclaw_profile_dir": "/tmp/profile"})
    assert collected.run_metadata_mappings["openclaw_profile_dirs"] == "/tmp/profile"
    padded = collect_result_metadata({"openclaw_profile_dir": "  /tmp/profile  "})
    assert padded.run_metadata_mappings["openclaw_profile_dirs"] == "  /tmp/profile  "
