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

"""OpenClaw artifact and identifier paths on Windows and C1 controls."""

from __future__ import annotations

from pathlib import Path

import pytest

from swe_runner.agents.openclaw.artifacts import OpenClawArtifacts, resolve_optional_path
from swe_runner.agents.openclaw.identifiers import build_openclaw_session_id, safe_session_component
from swe_runner.agents.openclaw.profile import OpenClawCaseProfileManager, validate_profile_instance_id
from swe_runner.common.path_validation import is_windows_reserved_name


def _artifacts(tmp_path: Path) -> OpenClawArtifacts:
    return OpenClawArtifacts.from_metadata(
        {
            "openclaw_profile_dir": str(tmp_path / "profile"),
            "openclaw_workspace_root": str(tmp_path / "workspace"),
        }
    )


def test_safe_session_component_avoids_windows_device_names() -> None:
    values = ("CON", "con", "NUL", "nul.txt", "COM1", "lpt9.log", "CON .txt", "NUL .json")
    for value in values:
        component = safe_session_component(value)
        assert not is_windows_reserved_name(component), (value, component)
        assert not component.endswith("."), (value, component)
        assert not component.startswith(("-", ".", "_")), (value, component)
        assert not component.endswith(("-", ".", "_")), (value, component)
        assert len(component.encode("utf-8")) <= 200, (value, component)
        assert component == safe_session_component(value)

    assert safe_session_component("CON") != safe_session_component("CON-")
    assert safe_session_component("CON") != safe_session_component("CON.")
    assert safe_session_component("CON.txt") != safe_session_component("CON")
    assert len({safe_session_component(value) for value in values}) == len(values)
    assert all(safe_session_component(value) != "instance" for value in values)


def test_build_openclaw_session_id_uses_safe_component_for_reserved_ids() -> None:
    for value in ("CON", "nul.txt", "NUL .json", "COM1", "LPT9.log"):
        session_id = build_openclaw_session_id(value)
        assert not is_windows_reserved_name(session_id), (value, session_id)
        assert session_id.startswith(safe_session_component(value) + "-"), (value, session_id)
        assert ":" not in session_id and "/" not in session_id, (value, session_id)


def test_artifacts_reject_windows_device_names_and_trailing_dots(tmp_path: Path) -> None:
    artifacts = _artifacts(tmp_path)
    for bad in ("CON", "con.txt", "NUL .json", "COM1", "LPT9.log", "sess.", "CON .txt"):
        assert artifacts.session_file("case-1", bad) is None, bad
        assert artifacts.trajectory_file("case-1", bad) is None, bad
        assert artifacts.plugin_extension_dir(bad) is None, bad
        assert artifacts.agent_sqlite_store(bad) is None, bad
        assert artifacts.workspace_path(".runner", bad) is None, bad
        assert artifacts.session_file(bad, "sess-1") is None, bad
        assert artifacts.trajectory_file(bad, "sess-1") is None, bad


def test_artifacts_keep_valid_spaced_and_dotted_segments(tmp_path: Path) -> None:
    artifacts = _artifacts(tmp_path)
    assert artifacts.session_file("case-1", "sess_1.2") == tmp_path / "profile/agents/case-1/sessions/sess_1.2.jsonl"
    assert artifacts.session_file("case 1", "my session") == (
        tmp_path / "profile/agents/case 1/sessions/my session.jsonl"
    )
    assert artifacts.plugin_extension_dir("tokenless.v2") == tmp_path / "profile/extensions/tokenless.v2"
    assert artifacts.workspace_path(".runner", "injection.json") == (
        tmp_path / "workspace/.runner/injection.json"
    )
    assert artifacts.workspace_path() == tmp_path / "workspace"


def test_artifacts_and_optional_path_reject_c1_controls(tmp_path: Path) -> None:
    artifacts = _artifacts(tmp_path)
    for bad in (
        "bad\x85path", "bad\x9fpath", "bad\x80", "profile\x85", "\x85profile",
        "sess\x85", "\x85sess", "sess\n", "sess\t",
    ):
        assert resolve_optional_path(bad) is None, repr(bad)
        assert artifacts.session_file("case-1", bad) is None, repr(bad)
        assert artifacts.trajectory_file("case-1", bad) is None, repr(bad)
        assert artifacts.plugin_extension_dir(bad) is None, repr(bad)
        assert artifacts.agent_sqlite_store(bad) is None, repr(bad)
        assert artifacts.workspace_path(".runner", bad) is None, repr(bad)

    for field in ("openclaw_profile_dir", "openclaw_config_path", "openclaw_workspace_root"):
        metadata = OpenClawArtifacts.from_metadata({field: "D:\\bad\x85path"})
        assert resolve_optional_path(getattr(metadata, field)) is None, field


def test_artifacts_reject_ascii_controls_and_keep_valid_metadata_paths(tmp_path: Path) -> None:
    artifacts = _artifacts(tmp_path)
    for bad in ("bad\x01path", "bad\x7fpath", "bad\x00path"):
        assert resolve_optional_path(bad) is None, repr(bad)
        assert artifacts.session_file("case-1", bad) is None, repr(bad)
        assert artifacts.workspace_path(".runner", bad) is None, repr(bad)
    assert resolve_optional_path(f"  {tmp_path / 'profile'}  ") == tmp_path / "profile"
    assert artifacts.profile_dir_path == tmp_path / "profile"
    assert artifacts.workspace_root_path == tmp_path / "workspace"


def test_artifacts_skip_metadata_roots_with_c1_controls() -> None:
    for field, attribute in (
        ("openclaw_profile_dir", "profile_dir_path"),
        ("openclaw_workspace_root", "workspace_root_path"),
    ):
        artifacts = OpenClawArtifacts.from_metadata({field: "root\x85dir"})
        assert getattr(artifacts, attribute) is None, field
        assert artifacts.session_file("case-1", "sess-1") is None, field
        assert artifacts.workspace_path(".runner", "injection.json") is None, field


def test_profile_instance_id_rejects_windows_device_names_and_trailing_space() -> None:
    for bad in (
        "CON", "nul.txt", "CON .txt", "case-1 ", "team/case ",
        "team/NUL", "team/aux .json", "team/ ",
    ):
        with pytest.raises(ValueError, match="Invalid OpenClaw instance_id"):
            validate_profile_instance_id(bad)

    for good in (
        "django__django-11099", "project bug", "org:repo__1", "a/..b", "中文/例",
        "foo.bar-1_2", "team/project/case-1", ".v1-test",
        "v1.0.", "٣.", "x//y", "case-1.",
    ):
        validate_profile_instance_id(good)


def test_profile_manager_rejects_windows_reserved_ids_before_creating_profiles(tmp_path: Path) -> None:
    manager = OpenClawCaseProfileManager(
        output_dir=tmp_path / "out",
        profile_link_root=tmp_path / "links",
    )
    for bad in ("CON", "nul.txt", "CON .txt", "team/NUL", "team/case "):
        with pytest.raises(ValueError, match="Invalid OpenClaw instance_id"):
            manager.prepare(bad)
    assert not (tmp_path / "out").exists()
    assert not (tmp_path / "links").exists()
