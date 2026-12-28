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

"""Regression tests for OpenClaw path, identifier, and image validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from swe_runner.agents.openclaw import config as config_mod
from swe_runner.agents.openclaw import sandbox as sandbox_mod
from swe_runner.agents.openclaw.artifacts import OpenClawArtifacts, resolve_optional_path
from swe_runner.agents.openclaw.identifiers import (
    build_openclaw_agent_id,
    build_openclaw_session_id,
    safe_session_component,
)
from swe_runner.agents.openclaw.sandbox import (
    OpenClawSandboxManager,
    OpenClawSandboxSpec,
)


@pytest.fixture(autouse=True)
def _clear_openclaw_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OPENCLAW_CONFIG_PATH", "OPENCLAW_STATE_DIR", "OPENCLAW_HOME"):
        monkeypatch.delenv(name, raising=False)


def _artifacts(tmp_path: Path) -> OpenClawArtifacts:
    return OpenClawArtifacts.from_metadata(
        {
            "openclaw_profile_dir": str(tmp_path / "profile"),
            "openclaw_workspace_root": str(tmp_path / "workspace"),
        }
    )


def _spec(
    tmp_path: Path,
    *,
    agent_id: str = "case-1",
    image_name: str = "swebench/img:latest",
) -> OpenClawSandboxSpec:
    testbed = tmp_path / "testbed"
    testbed.mkdir(parents=True, exist_ok=True)
    return OpenClawSandboxSpec(
        agent_id=agent_id,
        image_name=image_name,
        workspace_root=tmp_path / "workspace" / "openclaw-workspace",
        testbed_dir=testbed,
        agents_text="# guide",
    )


def test_artifacts_reject_drive_prefixed_control_and_overlong_segments(tmp_path: Path) -> None:
    artifacts = _artifacts(tmp_path)
    bad_segments = (
        "D:evil",
        "C:evil",
        "bad\nsession",
        "bad\rsession",
        "bad\x01session",
        "bad\x7fsession",
        "a" * 256,
    )
    for segment in bad_segments:
        assert artifacts.session_file("case-1", segment) is None, segment
        assert artifacts.trajectory_file("case-1", segment) is None, segment
        assert artifacts.plugin_extension_dir(segment) is None, segment
        assert artifacts.agent_sqlite_store(segment) is None, segment


def test_artifacts_preserve_valid_segments_and_enforce_filename_boundaries(tmp_path: Path) -> None:
    artifacts = _artifacts(tmp_path)
    assert artifacts.session_file("case-1", "sess_1.2") == tmp_path / "profile/agents/case-1/sessions/sess_1.2.jsonl"
    assert artifacts.trajectory_file("case-1", "sess_1.2") == (
        tmp_path / "profile/agents/case-1/sessions/sess_1.2.trajectory.jsonl"
    )
    assert artifacts.plugin_extension_dir("tokenless") == tmp_path / "profile/extensions/tokenless"
    assert artifacts.agent_sqlite_store("case-1") == tmp_path / "profile/agents/case-1/agent/openclaw-agent.sqlite"

    max_segment = "a" * 255
    assert artifacts.plugin_extension_dir(max_segment) == tmp_path / "profile/extensions" / max_segment
    assert artifacts.plugin_extension_dir("a" * 256) is None

    max_trajectory_session = "b" * (255 - len(".trajectory.jsonl"))
    assert artifacts.trajectory_file("case-1", max_trajectory_session) is not None
    assert artifacts.trajectory_file("case-1", "b" * (256 - len(".trajectory.jsonl"))) is None
    assert artifacts.session_file("case-1", "c" * (255 - len(".jsonl"))) is not None
    assert artifacts.session_file("case-1", "c" * (256 - len(".jsonl"))) is None


def test_workspace_path_rejects_unsafe_parts_and_keeps_valid_parts(tmp_path: Path) -> None:
    artifacts = _artifacts(tmp_path)
    assert artifacts.workspace_path(".runner", "tokenless", "injection.json") == (
        tmp_path / "workspace/.runner/tokenless/injection.json"
    )
    assert artifacts.workspace_path() == tmp_path / "workspace"
    for bad_part in ("../escape", "nested/path", "D:evil", "bad\npart", "a" * 256):
        assert artifacts.workspace_path(".runner", bad_part) is None, bad_part


def test_resolve_optional_path_rejects_control_characters(tmp_path: Path) -> None:
    valid = tmp_path / "profile"
    assert resolve_optional_path(f"  {valid}  ") == valid
    for bad_path in ("bad\npath", "bad\x01path", "bad\x7fpath", "bad\x00path"):
        assert resolve_optional_path(bad_path) is None, bad_path


@pytest.mark.parametrize(
    "bad_path",
    (
        "bad\x85path",  # C1 control
        "bad\u200bpath",  # zero-width space
        "bad\ufeffpath",  # byte-order mark
        "bad\u2028path",  # line separator
        "bad\u202epath",  # right-to-left override
        "\tprofile",
        "profile\n",
    ),
)
def test_resolve_optional_path_rejects_unicode_and_edge_controls_before_trimming(bad_path: str) -> None:
    assert resolve_optional_path(bad_path) is None


def test_safe_session_component_bounds_overlong_ids_without_collisions() -> None:
    assert safe_session_component("django/django#13448") == "django-django-13448"
    assert safe_session_component("   ") == "instance"
    assert safe_session_component("...") == "instance"

    first = safe_session_component("a" * 300)
    second = safe_session_component("a" * 299 + "b")
    assert len(first) <= 200
    assert len(second) <= 200
    assert first != second
    assert first == safe_session_component("a" * 300)
    assert not first.startswith(("-", ".", "_"))
    assert not first.endswith(("-", ".", "_"))

    unicode_first = safe_session_component("中" * 300)
    unicode_second = safe_session_component("中" * 299 + "文")
    assert len(unicode_first.encode("utf-8")) <= 200
    assert len(unicode_second.encode("utf-8")) <= 200
    assert unicode_first != unicode_second


def test_build_openclaw_session_id_and_agent_id_stay_bounded() -> None:
    session_id = build_openclaw_session_id("a" * 300)
    assert len(session_id) <= 209
    assert ":" not in session_id
    assert session_id.startswith(safe_session_component("a" * 300) + "-")
    unicode_session_id = build_openclaw_session_id("中" * 300)
    assert len(unicode_session_id.encode("utf-8")) <= 255
    agent_id = build_openclaw_agent_id("a" * 300)
    assert len(agent_id) <= 63


def test_config_env_paths_reject_control_characters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for env_name in ("OPENCLAW_STATE_DIR", "OPENCLAW_HOME"):
        for bad_value in ("bad\nstate", "bad\x01state", "bad\x7fstate"):
            monkeypatch.setenv(env_name, bad_value)
            with pytest.raises(RuntimeError, match=f"Invalid {env_name}"):
                config_mod.resolve_openclaw_state_dir()
            monkeypatch.delenv(env_name)

    for bad_value in ("bad\ncfg.json", "bad\x01cfg.json", "bad\x7fcfg.json"):
        monkeypatch.setenv("OPENCLAW_CONFIG_PATH", bad_value)
        with pytest.raises(RuntimeError, match="Invalid OPENCLAW_CONFIG_PATH"):
            config_mod.resolve_openclaw_config_path_from_env()
        monkeypatch.delenv("OPENCLAW_CONFIG_PATH")

    for bad_path in (Path("bad\ncfg.json"), Path("bad\x01cfg.json"), Path("bad\x7fcfg.json")):
        with pytest.raises(RuntimeError, match="Invalid OpenClaw config path"):
            config_mod.resolve_openclaw_config_path(bad_path)


def test_config_env_paths_reject_control_characters_before_trimming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    config_path = tmp_path / "openclaw.json"

    for blank_value in ("\t", "\n", "  \t\n  "):
        monkeypatch.setenv("OPENCLAW_CONFIG_PATH", blank_value)
        assert config_mod.resolve_openclaw_config_path_from_env() is None
        monkeypatch.delenv("OPENCLAW_CONFIG_PATH")

        for env_name in ("OPENCLAW_STATE_DIR", "OPENCLAW_HOME"):
            monkeypatch.setenv(env_name, blank_value)
            assert config_mod.resolve_openclaw_state_dir_from_env() is None
            assert config_mod.resolve_openclaw_state_dir() == Path.home() / ".openclaw"
            monkeypatch.delenv(env_name)

    monkeypatch.setenv("OPENCLAW_STATE_DIR", "  \t\n  ")
    monkeypatch.setenv("OPENCLAW_HOME", str(state_dir))
    assert config_mod.resolve_openclaw_state_dir() == state_dir
    monkeypatch.delenv("OPENCLAW_STATE_DIR")
    monkeypatch.delenv("OPENCLAW_HOME")

    for env_name in ("OPENCLAW_STATE_DIR", "OPENCLAW_HOME"):
        for bad_value in (
            f"{state_dir}\t",
            f"{state_dir}\n",
            f"\t{state_dir}",
            f" {state_dir}\r\n",
        ):
            monkeypatch.setenv(env_name, bad_value)
            with pytest.raises(RuntimeError, match=f"Invalid {env_name}"):
                config_mod.resolve_openclaw_state_dir()
            monkeypatch.delenv(env_name)

    for bad_value in (
        f"{config_path}\t",
        f"{config_path}\n",
        f"\t{config_path}",
        f" {config_path}\r\n",
    ):
        monkeypatch.setenv("OPENCLAW_CONFIG_PATH", bad_value)
        with pytest.raises(RuntimeError, match="Invalid OPENCLAW_CONFIG_PATH"):
            config_mod.resolve_openclaw_config_path_from_env()
        monkeypatch.delenv("OPENCLAW_CONFIG_PATH")


def test_config_env_paths_preserve_valid_spaced_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "custom state"
    state_dir.mkdir()
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state_dir))
    assert config_mod.resolve_openclaw_state_dir() == state_dir

    monkeypatch.setenv("OPENCLAW_STATE_DIR", " state ")
    assert config_mod.resolve_openclaw_state_dir() == Path(" state ")
    assert config_mod.resolve_openclaw_state_dir() != Path("state")

    config_path = tmp_path / "custom config.json"
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(config_path))
    assert config_mod.resolve_openclaw_config_path() == config_path
    assert config_mod.resolve_openclaw_config_path(config_path) == config_path

    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", " config.json ")
    assert config_mod.resolve_openclaw_config_path() == Path(" config.json ")
    assert config_mod.resolve_openclaw_config_path() != Path("config.json")


def test_sandbox_spec_rejects_whitespace_and_control_chars_in_image_name(tmp_path: Path) -> None:
    bad_image_names = (
        " swebench/img:latest",
        "swebench/img:latest ",
        "swe bench/img:latest",
        "swe\tbench/img:latest",
        "swe\nbench/img:latest",
        "swe\x01bench/img:latest",
        "swe\x7fbench/img:latest",
        "swe\u00a0bench/img:latest",
    )
    for image_name in bad_image_names:
        config_path = tmp_path / "openclaw.json"
        config_path.write_text('{"agents": {"list": []}}', encoding="utf-8")
        spec = _spec(tmp_path, image_name=image_name)
        manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1")
        with pytest.raises(RuntimeError, match="Invalid OpenClaw sandbox image_name"):
            manager.configure(spec)
        assert not spec.workspace_root.exists()

    for image_name in ("swebench/img:latest", "localhost:5000/repo/img:tag"):
        spec = _spec(tmp_path, image_name=image_name)
        sandbox_mod._validate_sandbox_spec(spec)


def test_sandbox_spec_rejects_unsafe_agent_ids_and_preserves_valid_ones(tmp_path: Path) -> None:
    bad_agent_ids = (
        "bad/agent",
        "bad\\agent",
        "bad\x01agent",
        "bad\x7fagent",
        "a" * 256,
    )
    for agent_id in bad_agent_ids:
        config_path = tmp_path / "openclaw.json"
        config_path.write_text('{"agents": {"list": []}}', encoding="utf-8")
        spec = _spec(tmp_path, agent_id=agent_id)
        manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1")
        with pytest.raises(RuntimeError, match="Invalid OpenClaw sandbox agent_id"):
            manager.configure(spec)
        assert not spec.workspace_root.exists()

    for agent_id in ("django__django-13448", "case-1", "a" * 255):
        spec = _spec(tmp_path, agent_id=agent_id)
        sandbox_mod._validate_sandbox_spec(spec)
