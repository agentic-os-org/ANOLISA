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

"""Regression tests for prompt resources, prompt building, Docker refs, and CoshAdapter."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.agents import AgentNotFoundError
from swe_runner.agents.cosh.adapter import CoshAdapter
from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.agents.openclaw.adapter import OpenClawAdapter
from swe_runner.common.commands import CommandResult
from swe_runner.common.models import AgentConfig, OutputConfig, Settings, SWEInstance
from swe_runner.run.prompting.prompt_resources import (
    SKILL_NAME,
    builtin_skill_available,
    load_builtin_skill_text,
    load_custom_prompt,
    load_optional_builtin_skill_text,
    load_required_custom_prompt,
    resolve_builtin_skill_path,
    resolve_custom_prompt_path,
)
from swe_runner.run.prompting.prompts import build_prompt
from swe_runner.run.workspace.docker_refs import (
    build_pull_image_name,
    get_docker_image_name,
    image_has_registry,
    safe_docker_name,
)


def _make_instance(
    *,
    instance_id: str = "django__django-1234",
    image_name: str | None = None,
    docker_image: str | None = None,
) -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id,
        repo="django/django",
        version="3.2",
        base_commit="abc123",
        problem_statement="Fix the ORM bug",
        patch="",
        test_patch="",
        image_name=image_name,
        docker_image=docker_image,
    )


@pytest.mark.parametrize(
    "image_name",
    [
        "python:3.12",
        "ubuntu@sha256:0123456789abcdef",
        "my.image",
        "sweb.eval.x86_64.django:latest",
        "localhost",
        "localhost:latest",
        "example.com/",
        "/repo:tag",
        ":5000/repo:tag",
        "registry:/repo:tag",
        "registry:abc/repo:tag",
        "registry:0/repo:tag",
        "registry:70000/repo:tag",
        "./repo:tag",
        "../repo:tag",
        "[:::]/repo:tag",
        "[::1]:70000/repo:tag",
    ],
)
def test_image_has_registry_rejects_slashless_and_malformed_references(image_name: str) -> None:
    assert image_has_registry(image_name) is False


@pytest.mark.parametrize(
    "image_name",
    [
        "localhost/repo:tag",
        "LOCALHOST/repo:tag",
        "localhost:5000/repo:tag",
        "registry:5000/repo:tag",
        "example.com/repo:tag",
        "example.com:5000/org/repo@sha256:abcdef012345",
        "127.0.0.1:5000/repo:tag",
        "[::1]/repo:tag",
        "[::1]:5000/repo:tag",
    ],
)
def test_image_has_registry_accepts_explicit_registry_hosts(image_name: str) -> None:
    assert image_has_registry(image_name) is True


def test_build_pull_image_name_normalizes_registry_and_avoids_prefix_duplication() -> None:
    assert build_pull_image_name("python:3.12", "mirror.local") == "mirror.local/python:3.12"
    assert build_pull_image_name("python@sha256:abc", "mirror.local") == "mirror.local/python@sha256:abc"
    assert build_pull_image_name("localhost:5000/python:3.12", "mirror.local") == "mirror.local/python:3.12"
    assert build_pull_image_name("swebench/repo:tag", "   ") == "swebench/repo:tag"
    assert build_pull_image_name("swebench/repo:tag", "///") == "swebench/repo:tag"
    assert (
        build_pull_image_name("mirror.local/cache/swebench/repo:tag", "mirror.local/cache/")
        == "mirror.local/cache/swebench/repo:tag"
    )


def test_get_docker_image_name_and_safe_docker_name_edge_cases() -> None:
    assert (
        get_docker_image_name(_make_instance(image_name="   ", docker_image="  registry.local/img:1  "))
        == "registry.local/img:1"
    )
    assert (
        get_docker_image_name(_make_instance(image_name="   ", docker_image="  "))
        == "swebench/sweb.eval.x86_64.django_1776_django-1234:latest"
    )
    with pytest.raises(ValueError, match="non-empty"):
        safe_docker_name("")
    with pytest.raises(ValueError, match="non-empty"):
        safe_docker_name("   ")
    with pytest.raises(ValueError, match="non-empty"):
        get_docker_image_name(_make_instance(instance_id="  ", image_name="", docker_image=""))


def test_docker_entry_rejects_empty_instance_id_before_docker_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from swe_runner.run.workspace.docker import DockerManager, prepare_workspace_from_image

    called: list[object] = []
    monkeypatch.setattr(
        "swe_runner.run.workspace.docker.run_command",
        lambda *args, **kwargs: called.append((args, kwargs)),
    )
    for bad_id in ("", "   "):
        with pytest.raises(ValueError, match="non-empty"):
            prepare_workspace_from_image("img:latest", instance_id=bad_id)
        with pytest.raises(ValueError, match="non-empty"):
            DockerManager("img:latest", instance_id=bad_id)
    assert called == []


@pytest.mark.parametrize(
    "bad_instance_id",
    ["", ".", "..", "../secret", "/etc/passwd", "nested/file", "nested\\file", "bad\x00id"],
)
def test_resolve_custom_prompt_path_rejects_path_traversal(tmp_path: Path, bad_instance_id: str) -> None:
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    with pytest.raises(ValueError):
        resolve_custom_prompt_path(bad_instance_id, prompts_dir)
    with pytest.raises(ValueError):
        load_custom_prompt(bad_instance_id, prompts_dir=prompts_dir)


def test_resolve_custom_prompt_path_rejects_escaping_symlink_and_expands_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    escape_link = prompts_dir / "django__django-1234"
    escape_link.symlink_to(outside)

    with pytest.raises(ValueError, match="escapes prompts directory"):
        resolve_custom_prompt_path("django__django-1234", prompts_dir)

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    assert resolve_custom_prompt_path("django__django-1234", Path("~/prompts")) == home / "prompts/django__django-1234"
    assert resolve_builtin_skill_path(Path("~/skills")) == home / "skills" / SKILL_NAME / "SKILL.md"


def test_prompt_and_skill_loaders_handle_invalid_utf8_empty_and_bom(tmp_path: Path) -> None:
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "bad-utf8").write_bytes(b"\xff\xfe\x80")
    (prompts_dir / "bom-only").write_bytes(b"\xef\xbb\xbf  \n")
    (prompts_dir / "bom-valid").write_bytes(b"\xef\xbb\xbfFollow custom rules\n")

    assert load_custom_prompt("bad-utf8", prompts_dir=prompts_dir) is None
    with pytest.raises(RuntimeError, match="Failed to load per-case prompt"):
        load_required_custom_prompt("bad-utf8", prompts_dir=prompts_dir)
    assert load_custom_prompt("bom-only", prompts_dir=prompts_dir) is None
    assert load_custom_prompt("bom-valid", prompts_dir=prompts_dir) == "Follow custom rules"

    skills_dir = tmp_path / "skills"
    skill_path = skills_dir / SKILL_NAME / "SKILL.md"
    skill_path.parent.mkdir(parents=True)

    skill_path.write_bytes(b"\xff\xfe\x80")
    assert builtin_skill_available(skills_dir=skills_dir) is False
    assert load_optional_builtin_skill_text(skills_dir=skills_dir) is None
    with pytest.raises(RuntimeError, match="Failed to load SWE-bench skill"):
        load_builtin_skill_text(skills_dir=skills_dir)

    skill_path.write_bytes(b"\xef\xbb\xbf   \n")
    assert builtin_skill_available(skills_dir=skills_dir) is False

    skill_path.write_bytes(b"\xef\xbb\xbf# Skill Rules\n")
    assert builtin_skill_available(skills_dir=skills_dir) is True
    assert load_builtin_skill_text(skills_dir=skills_dir) == "# Skill Rules"


def test_build_prompt_validates_modes_and_skips_unusable_skill(tmp_path: Path) -> None:
    instance = _make_instance()
    with pytest.raises(ValueError, match="mutually exclusive"):
        build_prompt(instance, Path("/testbed"), "test-container", use_skill=True, use_per_case_prompt=True)

    for bad_container in ("", "   ", "bad container", "c1\nc2"):
        with pytest.raises(ValueError, match="container_name"):
            build_prompt(instance, Path("/testbed"), bad_container)

    with pytest.raises(ValueError, match="work_dir"):
        build_prompt(instance, Path("/testbed\nevil"), "test-container")

    skills_dir = tmp_path / "skills"
    skill_path = skills_dir / SKILL_NAME / "SKILL.md"
    skill_path.parent.mkdir(parents=True)
    skill_path.write_text("   \n", encoding="utf-8")

    prompt = build_prompt(instance, Path("/testbed"), "test-container", use_skill=True, skills_dir=skills_dir)
    assert prompt.startswith("<pr_description>\n")
    assert "Use the `swe-bench-patch-generation` skill for this task." not in prompt


@pytest.mark.parametrize(
    ("agent_timeout", "expected_container_timeout"),
    [(1800, "2h"), (7200, "7800"), (10800, "11400")],
)
def test_cosh_prepare_sizes_container_timeout_and_sanitizes_image_name(
    tmp_path: Path, agent_timeout: int, expected_container_timeout: str
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    docker = MagicMock()
    docker.start.return_value = work_dir
    docker.container_name = "swe-django__django-1234"
    instance = _make_instance(image_name="   ", docker_image="  mirror.local/sweb:1  ")
    settings = Settings(agent=AgentConfig(name="cosh", timeout=agent_timeout, step_limit=5))

    with (
        patch("swe_runner.agents.cosh.adapter.DockerManager", return_value=docker) as mock_docker_cls,
        patch("swe_runner.agents.cosh.adapter.get_git_revision", return_value="abc123"),
    ):
        prepared = CoshAdapter().prepare(instance, settings)

    mock_docker_cls.assert_called_once_with(
        "mirror.local/sweb:1",
        instance_id="django__django-1234",
        container_timeout=expected_container_timeout,
        pull_registry=None,
    )
    assert prepared.metadata["docker_image_name"] == "mirror.local/sweb:1"
    assert "swe-django__django-1234" in prepared.prompt


def test_cosh_run_places_options_before_prompt_and_distinguishes_missing_workdir(tmp_path: Path) -> None:
    missing_dir = tmp_path / "missing-work"
    prepared = PreparedAgentRun(
        instance=_make_instance(),
        settings=Settings(agent=AgentConfig(name="cosh", timeout=60, step_limit=10)),
        work_dir=missing_dir,
        prompt="fix the bug",
        timeout=60,
        max_turns=10,
    )
    adapter = CoshAdapter()

    with patch(
        "swe_runner.agents.cosh.adapter.run_command",
        return_value=CommandResult(args=("cosh",), returncode=0, stdout="ok", stderr=""),
    ) as mock_run:
        adapter.run(prepared)
    assert mock_run.call_args.args[0] == ["cosh", "--yolo", "--max-session-turns", "10", "fix the bug"]

    with (
        patch(
            "swe_runner.agents.cosh.adapter.run_command",
            side_effect=FileNotFoundError(2, "No such file or directory", str(missing_dir)),
        ),
        pytest.raises(FileNotFoundError, match="Working directory not found"),
    ):
        adapter.run(prepared)

    with (
        patch(
            "swe_runner.agents.cosh.adapter.run_command",
            side_effect=FileNotFoundError(2, "No such file or directory", "cosh"),
        ),
        pytest.raises(AgentNotFoundError, match="'cosh' not found in PATH"),
    ):
        adapter.run(prepared)


def test_openclaw_prepare_validates_inputs_before_workspace_allocation(tmp_path: Path) -> None:
    workspace_root = tmp_path / "openclaw-case"
    unrelated_dir = tmp_path / "unrelated"
    unrelated_dir.mkdir()
    prepare_workspace = MagicMock()

    adapter = OpenClawAdapter()
    conflicting_settings = Settings.model_construct(
        agent=AgentConfig.model_construct(name="openclaw", use_skill=True, per_case_prompt=True),
        output=OutputConfig(output_dir=tmp_path / "out"),
    )
    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", prepare_workspace),
        pytest.raises(RuntimeError, match="only one prompt guidance mode"),
    ):
        adapter.prepare(_make_instance(), conflicting_settings)
    prepare_workspace.assert_not_called()
    assert not workspace_root.exists()

    bad_prompt_settings = Settings(
        agent=AgentConfig(name="openclaw", per_case_prompt=True, prompts_dir=tmp_path / "prompts"),
        output=OutputConfig(output_dir=tmp_path / "out"),
    )
    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", prepare_workspace),
        pytest.raises(ValueError),
    ):
        adapter.prepare(_make_instance(instance_id="../escape"), bad_prompt_settings)
    prepare_workspace.assert_not_called()
    assert not workspace_root.exists()
    assert unrelated_dir.exists()


def test_openclaw_prepare_cleans_allocated_workspace_on_failure_and_keeps_on_success(tmp_path: Path) -> None:
    workspace_root = tmp_path / "openclaw-case"
    unrelated_dir = tmp_path / "unrelated"
    unrelated_dir.mkdir()

    def fake_prepare_workspace(_image: str, *, instance_id: str, work_dir: Path, pull_registry: str | None) -> Path:
        del instance_id, pull_registry
        work_dir.mkdir(parents=True, exist_ok=True)
        return work_dir

    profile = MagicMock()
    profile.name = "profile-1"
    profile.directory = tmp_path / "profile-dir"
    profile.config_path = tmp_path / "profile-dir" / "openclaw.json"
    profile_manager = MagicMock()
    profile_manager.prepare.return_value = profile

    sandbox_manager = MagicMock()
    sandbox_manager.configure.side_effect = RuntimeError("sandbox configure boom")

    settings = Settings(
        agent=AgentConfig(name="openclaw"),
        output=OutputConfig(output_dir=tmp_path / "out"),
    )
    adapter = OpenClawAdapter()

    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", side_effect=fake_prepare_workspace),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", return_value="abc123"),
        patch("swe_runner.agents.openclaw.adapter.OpenClawCaseProfileManager", return_value=profile_manager),
        patch("swe_runner.agents.openclaw.adapter.OpenClawSandboxManager", return_value=sandbox_manager),
        pytest.raises(RuntimeError, match="sandbox configure boom"),
    ):
        adapter.prepare(_make_instance(), settings)

    assert not workspace_root.exists()
    assert unrelated_dir.exists()
    profile_manager.cleanup_link.assert_called_once_with(profile)
    sandbox_manager.remove_agent_containers.assert_not_called()

    sandbox_manager.configure.side_effect = None
    profile_manager.cleanup_link.reset_mock()
    sandbox_manager.remove_agent_containers.reset_mock()

    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", side_effect=fake_prepare_workspace),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", return_value="abc123"),
        patch("swe_runner.agents.openclaw.adapter.OpenClawCaseProfileManager", return_value=profile_manager),
        patch("swe_runner.agents.openclaw.adapter.OpenClawSandboxManager", return_value=sandbox_manager),
    ):
        prepared = adapter.prepare(_make_instance(), settings)

    assert workspace_root.exists()
    assert prepared.work_dir == workspace_root / "repo"
    profile_manager.cleanup_link.assert_not_called()
    sandbox_manager.remove_agent_containers.assert_not_called()


def test_openclaw_prepare_preserves_borrowed_profile_link_and_cleans_created_link_on_failure(tmp_path: Path) -> None:
    workspace_root = tmp_path / "openclaw-case"

    def fake_prepare_workspace(_image: str, *, instance_id: str, work_dir: Path, pull_registry: str | None) -> Path:
        del instance_id, pull_registry
        work_dir.mkdir(parents=True, exist_ok=True)
        return work_dir

    profile = MagicMock()
    profile.name = "profile-1"
    profile.directory = tmp_path / "profile-dir"
    profile.config_path = tmp_path / "profile-dir" / "openclaw.json"
    profile.created_link = False
    profile_manager = MagicMock()
    profile_manager.prepare.return_value = profile

    sandbox_manager = MagicMock()
    sandbox_manager.configure.side_effect = RuntimeError("sandbox configure boom")

    settings = Settings(
        agent=AgentConfig(name="openclaw"),
        output=OutputConfig(output_dir=tmp_path / "out"),
    )
    adapter = OpenClawAdapter()

    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", side_effect=fake_prepare_workspace),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", return_value="abc123"),
        patch("swe_runner.agents.openclaw.adapter.OpenClawCaseProfileManager", return_value=profile_manager),
        patch("swe_runner.agents.openclaw.adapter.OpenClawSandboxManager", return_value=sandbox_manager),
        pytest.raises(RuntimeError, match="sandbox configure boom"),
    ):
        adapter.prepare(_make_instance(), settings)

    profile_manager.cleanup_link.assert_not_called()

    profile_manager.cleanup_link.reset_mock()
    profile.created_link = True

    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", side_effect=fake_prepare_workspace),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", return_value="abc123"),
        patch("swe_runner.agents.openclaw.adapter.OpenClawCaseProfileManager", return_value=profile_manager),
        patch("swe_runner.agents.openclaw.adapter.OpenClawSandboxManager", return_value=sandbox_manager),
        pytest.raises(RuntimeError, match="sandbox configure boom"),
    ):
        adapter.prepare(_make_instance(), settings)

    profile_manager.cleanup_link.assert_called_once_with(profile)
    sandbox_manager.remove_agent_containers.assert_not_called()


def test_openclaw_prepare_cleans_acquired_sandbox_on_post_acquisition_failure_and_preserves_error(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "openclaw-case"

    def fake_prepare_workspace(_image: str, *, instance_id: str, work_dir: Path, pull_registry: str | None) -> Path:
        del instance_id, pull_registry
        work_dir.mkdir(parents=True, exist_ok=True)
        return work_dir

    profile = MagicMock()
    profile.name = "profile-1"
    profile.directory = tmp_path / "profile-dir"
    profile.config_path = tmp_path / "profile-dir" / "openclaw.json"
    profile.created_link = True
    profile_manager = MagicMock()
    profile_manager.prepare.return_value = profile
    profile_manager.cleanup_link.side_effect = OSError("cleanup link failed")

    sandbox_manager = MagicMock()

    def acquire_then_fail(_spec: object) -> None:
        sandbox_manager.sandbox_acquired = True
        raise RuntimeError("post-acquisition check boom")

    sandbox_manager.configure.side_effect = acquire_then_fail
    sandbox_manager.remove_agent_containers.side_effect = RuntimeError("cleanup sandbox failed")

    settings = Settings(
        agent=AgentConfig(name="openclaw"),
        output=OutputConfig(output_dir=tmp_path / "out"),
    )
    adapter = OpenClawAdapter()

    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", side_effect=fake_prepare_workspace),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", return_value="abc123"),
        patch("swe_runner.agents.openclaw.adapter.OpenClawCaseProfileManager", return_value=profile_manager),
        patch("swe_runner.agents.openclaw.adapter.OpenClawSandboxManager", return_value=sandbox_manager),
        pytest.raises(RuntimeError, match="post-acquisition check boom"),
    ):
        adapter.prepare(_make_instance(), settings)

    assert not workspace_root.exists()
    profile_manager.cleanup_link.assert_called_once_with(profile)
    sandbox_manager.remove_agent_containers.assert_called_once()


def test_openclaw_prepare_real_sandbox_manager_tracks_acquisition_before_cleanup(tmp_path: Path) -> None:
    from swe_runner.common.commands import CommandResult

    workspace_root = tmp_path / "openclaw-case"
    profile_dir = tmp_path / "profile-dir"
    profile_dir.mkdir(parents=True)
    config_path = profile_dir / "openclaw.json"
    config_path.write_text('{"agents": {"list": []}}', encoding="utf-8")

    def fake_prepare_workspace(_image: str, *, instance_id: str, work_dir: Path, pull_registry: str | None) -> Path:
        del instance_id, pull_registry
        work_dir.mkdir(parents=True, exist_ok=True)
        return work_dir

    profile = MagicMock()
    profile.name = "profile-1"
    profile.directory = profile_dir
    profile.config_path = config_path
    profile.created_link = False
    profile_manager = MagicMock()
    profile_manager.prepare.return_value = profile

    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        commands.append(cmd)
        if "explain" in cmd:
            return CommandResult(args=tuple(cmd), returncode=0, stdout="not-json", stderr="")
        return CommandResult(args=tuple(cmd), returncode=0, stdout="", stderr="")

    settings = Settings(
        agent=AgentConfig(name="openclaw"),
        output=OutputConfig(output_dir=tmp_path / "out"),
    )
    adapter = OpenClawAdapter()

    # (a) Pre-acquisition failure (invalid JSON config before sandbox recreate) -> no sandbox commands run
    config_path.write_text("{invalid", encoding="utf-8")
    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", side_effect=fake_prepare_workspace),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", return_value="abc123"),
        patch("swe_runner.agents.openclaw.adapter.OpenClawCaseProfileManager", return_value=profile_manager),
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run),
        pytest.raises((RuntimeError, ValueError)),
    ):
        adapter.prepare(_make_instance(), settings)
    assert commands == []
    assert not workspace_root.exists()
    profile_manager.cleanup_link.assert_not_called()

    # (b) Post-acquisition failure (sandbox recreate succeeds, explain fails) -> teardown runs once on cleanup
    config_path.write_text('{"agents": {"list": []}}', encoding="utf-8")
    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", side_effect=fake_prepare_workspace),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", return_value="abc123"),
        patch("swe_runner.agents.openclaw.adapter.OpenClawCaseProfileManager", return_value=profile_manager),
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run),
        pytest.raises(RuntimeError, match="invalid JSON"),
    ):
        adapter.prepare(_make_instance(), settings)

    recreate_calls = [cmd for cmd in commands if "recreate" in cmd]
    assert len(recreate_calls) == 2
    assert not workspace_root.exists()
    profile_manager.cleanup_link.assert_not_called()
