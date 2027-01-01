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

"""Hardening tests for OpenClaw config loading, profile rollback, sandbox cleanup, and prepare ownership."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.agents import AgentEnvironmentError
from swe_runner.agents.openclaw.adapter import OpenClawAdapter
from swe_runner.agents.openclaw.config import load_openclaw_config, resolve_openclaw_config_path
from swe_runner.agents.openclaw.profile import OpenClawCaseProfile, OpenClawCaseProfileManager
from swe_runner.agents.openclaw.sandbox import (
    OpenClawSandboxManager,
    validate_staged_openclaw_profile,
)
from swe_runner.common.commands import CommandResult
from swe_runner.common.models import AgentConfig, Settings, SWEInstance


def _make_instance(instance_id: str = "django__django-13448") -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id,
        repo="django/django",
        version="1",
        base_commit="abc123",
        problem_statement="Fix it",
        patch="",
        test_patch="",
    )


def _make_settings(
    tmp_path: Path,
    *,
    tokenless: bool = False,
    headroom: bool = False,
    use_skill: bool = False,
    per_case_prompt: bool = False,
    base_config: Path | None = None,
) -> Settings:
    return Settings(
        agent=AgentConfig(
            name="openclaw",
            timeout=1800,
            step_limit=200,
            workers=1,
            tokenless=tokenless,
            headroom=headroom,
            use_skill=use_skill,
            per_case_prompt=per_case_prompt,
            base_config=base_config,
        ),
        output={"output_dir": tmp_path / "run"},
    )


# ---------------------------------------------------------------------------
# config.py hardening
# ---------------------------------------------------------------------------


def test_resolve_openclaw_config_path_expands_explicit_tilde(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    resolved = resolve_openclaw_config_path(Path("~/custom/openclaw.json"))

    assert resolved == home / "custom" / "openclaw.json"


@pytest.mark.parametrize("raw_content", ["{invalid json5", ""])
def test_load_openclaw_config_wraps_malformed_json5_into_runtime_error(
    tmp_path: Path, raw_content: str
) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(raw_content, encoding="utf-8")

    with pytest.raises(RuntimeError, match="Invalid OpenClaw config in") as exc_info:
        load_openclaw_config(cfg)

    assert isinstance(exc_info.value.__cause__, ValueError)


@pytest.mark.parametrize("raw_content", ["[]", "123", '"string"', "null", "true"])
def test_load_openclaw_config_rejects_non_object_root_values(tmp_path: Path, raw_content: str) -> None:
    cfg = tmp_path / "openclaw.json"
    cfg.write_text(raw_content, encoding="utf-8")

    with pytest.raises(RuntimeError, match="Invalid OpenClaw config: root value must be an object"):
        load_openclaw_config(cfg)


# ---------------------------------------------------------------------------
# profile.py hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("error_type", [KeyboardInterrupt, SystemExit])
def test_profile_install_restores_previous_dir_on_base_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_type: type[BaseException]
) -> None:
    base = tmp_path / "base.json"
    base.write_text('{"provider":"next"}', encoding="utf-8")
    output_dir = tmp_path / "runs"
    manager = OpenClawCaseProfileManager(
        output_dir=output_dir,
        base_config_path=base,
        profile_link_root=tmp_path / "links",
    )
    profile_dir = output_dir.resolve() / "openclaw-profiles" / "case-1"
    transcript = profile_dir / "agents" / "main" / "sessions" / "history.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(b'{"role":"assistant","content":"keep me"}\n')
    (profile_dir / "openclaw.json").write_text('{"provider":"original"}', encoding="utf-8")

    real_rename = Path.rename
    error = error_type("interrupted install")

    def fail_staged_install(self_path: Path, destination: Path) -> Path:
        if destination == profile_dir and self_path.name == "new":
            raise error
        return real_rename(self_path, destination)

    monkeypatch.setattr(manager, "_ensure_profile_link", lambda _link, _target: False)
    monkeypatch.setattr(Path, "rename", fail_staged_install)

    with pytest.raises(error_type) as caught:
        manager.prepare("case-1")

    assert caught.value is error
    assert transcript.read_bytes() == b'{"role":"assistant","content":"keep me"}\n'
    assert (profile_dir / "openclaw.json").read_text(encoding="utf-8") == '{"provider":"original"}'
    assert not list(output_dir.resolve().glob(".profile-*"))


def test_profile_install_preserves_backup_and_primary_error_when_restore_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base.json"
    base.write_text('{"provider":"next"}', encoding="utf-8")
    output_dir = tmp_path / "runs"
    manager = OpenClawCaseProfileManager(
        output_dir=output_dir,
        base_config_path=base,
        profile_link_root=tmp_path / "links",
    )
    profile_dir = output_dir.resolve() / "openclaw-profiles" / "case-1"
    transcript = profile_dir / "agents" / "main" / "sessions" / "history.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(b'{"role":"assistant","content":"precious"}\n')
    (profile_dir / "openclaw.json").write_text('{"provider":"original"}', encoding="utf-8")

    real_rename = Path.rename
    primary = KeyboardInterrupt("primary install interrupt")

    def fail_install_and_restore(self_path: Path, destination: Path) -> Path:
        if destination == profile_dir and self_path.name == "new":
            raise primary
        if destination == profile_dir and self_path.name == "previous":
            raise OSError("restore rename failed")
        return real_rename(self_path, destination)

    monkeypatch.setattr(manager, "_ensure_profile_link", lambda _link, _target: False)
    monkeypatch.setattr(Path, "rename", fail_install_and_restore)

    with pytest.raises(KeyboardInterrupt) as caught:
        manager.prepare("case-1")

    assert caught.value is primary
    scratch_dirs = list(output_dir.resolve().glob(".profile-*"))
    assert len(scratch_dirs) == 1
    preserved = scratch_dirs[0] / "previous" / "agents" / "main" / "sessions" / "history.jsonl"
    assert preserved.read_bytes() == b'{"role":"assistant","content":"precious"}\n'


def test_profile_prepare_staged_failure_preserves_existing_profile_without_creating_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base.json"
    base.write_text('{"provider":"next"}', encoding="utf-8")
    output_dir = tmp_path / "runs"
    manager = OpenClawCaseProfileManager(
        output_dir=output_dir,
        base_config_path=base,
        profile_link_root=tmp_path / "links",
    )
    profile_dir = output_dir.resolve() / "openclaw-profiles" / "case-1"
    transcript = profile_dir / "agents" / "main" / "sessions" / "history.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(b'{"role":"assistant","content":"original"}\n')
    (profile_dir / "openclaw.json").write_text('{"provider":"original"}', encoding="utf-8")

    ensure_link = MagicMock(return_value=True)
    monkeypatch.setattr(manager, "_ensure_profile_link", ensure_link)

    seen_staged: list[Path] = []

    def reject_staged(staged: Path) -> None:
        seen_staged.append(staged)
        assert (staged / "openclaw.json").read_text(encoding="utf-8") == '{"provider":"next"}'
        raise RuntimeError("staged validation failed")

    with pytest.raises(RuntimeError, match="staged validation failed"):
        manager.prepare("case-1", prepare_staged=reject_staged)

    assert len(seen_staged) == 1
    ensure_link.assert_not_called()
    assert transcript.read_bytes() == b'{"role":"assistant","content":"original"}\n'
    assert (profile_dir / "openclaw.json").read_text(encoding="utf-8") == '{"provider":"original"}'
    assert not list(output_dir.resolve().glob(".profile-*"))


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation requires platform privileges")
@pytest.mark.parametrize("error_type", [KeyboardInterrupt, SystemExit])
def test_profile_install_base_exception_restores_previous_and_unlinks_new_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_type: type[BaseException]
) -> None:
    base = tmp_path / "base.json"
    base.write_text('{"provider":"original"}', encoding="utf-8")
    links = tmp_path / "links"
    links.mkdir()
    manager = OpenClawCaseProfileManager(output_dir=tmp_path / "runs", base_config_path=base, profile_link_root=links)
    original = manager.prepare("case-1")
    transcript = original.directory / "agents" / "main" / "sessions" / "history.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_bytes(b'{"role":"assistant","content":"saved"}\n')
    manager.cleanup_link(original)

    base.write_text('{"provider":"next"}', encoding="utf-8")
    real_rename = Path.rename
    error = error_type("interrupted during swap")

    def fail_install(self_path: Path, destination: Path) -> Path:
        if destination == original.directory and self_path.name == "new":
            raise error
        return real_rename(self_path, destination)

    monkeypatch.setattr(Path, "rename", fail_install)
    with pytest.raises(error_type) as caught:
        manager.prepare("case-1")

    assert caught.value is error
    assert transcript.read_bytes() == b'{"role":"assistant","content":"saved"}\n'
    assert original.config_path.read_text(encoding="utf-8") == '{"provider":"original"}'
    assert not original.link_path.is_symlink()


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation requires platform privileges")
def test_profile_install_unlink_oserror_does_not_mask_primary_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "base.json"
    base.write_text('{"provider":"first"}', encoding="utf-8")
    links = tmp_path / "links"
    links.mkdir()
    manager = OpenClawCaseProfileManager(output_dir=tmp_path / "runs", base_config_path=base, profile_link_root=links)
    real_rename = Path.rename
    primary = KeyboardInterrupt("primary swap interrupt")

    def fail_install(self_path: Path, destination: Path) -> Path:
        if self_path.name == "new":
            raise primary
        return real_rename(self_path, destination)

    monkeypatch.setattr(Path, "rename", fail_install)
    monkeypatch.setattr(Path, "unlink", lambda self_path, *args, **kwargs: (_ for _ in ()).throw(OSError("denied")))

    with pytest.raises(KeyboardInterrupt) as caught:
        manager.prepare("case-1")

    assert caught.value is primary


# ---------------------------------------------------------------------------
# sandbox.py hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_config", "kwargs", "expected_match"),
    [
        ("{not-json5", {}, "Invalid OpenClaw config in"),
        ("[]", {}, "root value must be an object"),
        ('{"agents": "bad"}', {}, "agents must be an object"),
        ('{"agents": {"list": "bad"}}', {}, "agents.list must be an array"),
        ('{"agents": {"defaults": "bad"}}', {}, "agents.defaults must be an object"),
        ('{"agents": {"defaults": {"params": "bad"}}}', {}, "agents.defaults.params must be an object"),
        (
            '{"agents": {"defaults": {"params": {"extra_body": "bad"}}}}',
            {},
            "agents.defaults.params.extra_body must be an object",
        ),
        ('{"plugins": "bad"}', {}, "plugins must be an object"),
        ('{"plugins": {"entries": "bad"}}', {"tokenless": True}, "plugins.entries must be an object"),
        ('{"plugins": {"entries": {"tokenless": "bad"}}}', {"tokenless": True}, "plugins.entries.tokenless must be"),
        (
            '{"plugins": {"entries": {"tokenless": {"config": "bad"}}}}',
            {"tokenless": True},
            "plugins.entries.tokenless.config must be an object",
        ),
        ('{"plugins": {"allow": "bad"}}', {"headroom": True}, "plugins.allow must be an array"),
        ('{"plugins": {"slots": "bad"}}', {"headroom": True}, "plugins.slots must be an object"),
    ],
)
def test_validate_staged_openclaw_profile_rejects_invalid_configs(
    tmp_path: Path, raw_config: str, kwargs: dict[str, object], expected_match: str
) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "openclaw.json").write_text(raw_config, encoding="utf-8")

    with pytest.raises(RuntimeError, match=expected_match):
        validate_staged_openclaw_profile(staged, **kwargs)  # type: ignore[arg-type]


def test_validate_staged_openclaw_profile_leaves_staged_file_untouched_when_valid(tmp_path: Path) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    original_text = '{"agents": {"list": [{"id": "main"}]}, "plugins": {"slots": {"contextEngine": "headroom"}}}'
    config_file = staged / "openclaw.json"
    config_file.write_text(original_text, encoding="utf-8")

    validate_staged_openclaw_profile(staged)

    assert config_file.read_text(encoding="utf-8") == original_text


def test_validate_staged_openclaw_profile_checks_tokenless_and_headroom_host_prerequisites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "openclaw.json").write_text('{"agents": {"list": []}}', encoding="utf-8")

    missing_ext = tmp_path / "missing-extensions"
    monkeypatch.setattr("swe_runner.agents.openclaw.sandbox._HOST_OPENCLAW_EXTENSIONS_DIR", missing_ext)
    monkeypatch.setattr("swe_runner.agents.openclaw.sandbox._HOST_TOKENLESS_BIN_DIR", tmp_path / "no-bin")
    monkeypatch.setattr("swe_runner.agents.openclaw.sandbox._HOST_TOKENLESS_EXTRA_BIN_DIRS", ())
    monkeypatch.setattr("swe_runner.agents.openclaw.sandbox.shutil.which", lambda _name: None)

    with pytest.raises(RuntimeError, match="--tokenless"):
        validate_staged_openclaw_profile(staged, tokenless=True)

    with pytest.raises(RuntimeError, match="--headroom"):
        validate_staged_openclaw_profile(staged, headroom=True)

    # Create tokenless extension but leave binary missing -> should fail on binary lookup.
    tokenless_ext = missing_ext / "tokenless"
    tokenless_ext.mkdir(parents=True)
    (tokenless_ext / "openclaw.plugin.json").write_text('{"id":"tokenless"}', encoding="utf-8")

    with pytest.raises(RuntimeError, match="Executable Tokenless binary 'tokenless' not found"):
        validate_staged_openclaw_profile(staged, tokenless=True)


@pytest.mark.parametrize(
    "recreate_error",
    [
        subprocess.CalledProcessError(returncode=1, cmd=["openclaw"], stderr="boom"),
        subprocess.TimeoutExpired(cmd=["openclaw"], timeout=120),
    ],
)
def test_remove_agent_containers_still_reaps_stale_containers_when_recreate_fails(
    tmp_path: Path, recreate_error: Exception
) -> None:
    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1")
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> CommandResult:
        commands.append(cmd)
        if cmd[0] == "openclaw":
            raise recreate_error
        if cmd[:2] == ["docker", "ps"]:
            return CommandResult(args=tuple(cmd), returncode=0, stdout="cid-1\ncid-2\n", stderr="")
        return CommandResult(args=tuple(cmd), returncode=0, stdout="", stderr="")

    expected_exc: type[Exception] = (
        RuntimeError if isinstance(recreate_error, subprocess.TimeoutExpired) else type(recreate_error)
    )
    with (
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run),
        pytest.raises(expected_exc) as caught,
    ):
        manager.remove_agent_containers("case-1")

    if isinstance(recreate_error, subprocess.TimeoutExpired):
        assert "OpenClaw sandbox recreate timed out for case-1 after 120s" in str(caught.value)
        assert caught.value.__cause__ is recreate_error
    else:
        assert caught.value is recreate_error
    assert [
        "docker",
        "ps",
        "-aq",
        "--filter",
        "label=openclaw.sessionKey=agent:case-1:main",
    ] in commands
    assert ["docker", "rm", "-f", "cid-1", "cid-2"] in commands


@pytest.mark.parametrize("fail_step", ["ps", "rm"])
@pytest.mark.parametrize(
    "docker_error",
    [
        OSError("docker binary missing"),
        subprocess.TimeoutExpired(cmd=["docker"], timeout=30),
        subprocess.CalledProcessError(returncode=1, cmd=["docker"]),
    ],
)
def test_remove_stale_agent_containers_swallows_docker_errors(
    tmp_path: Path, fail_step: str, docker_error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1")

    def fake_run(cmd: list[str], **kwargs: object) -> CommandResult:
        if cmd[:2] == ["docker", "ps"]:
            if fail_step == "ps":
                raise docker_error
            return CommandResult(args=tuple(cmd), returncode=0, stdout="cid-1\n", stderr="")
        if cmd[:2] == ["docker", "rm"] and fail_step == "rm":
            raise docker_error
        return CommandResult(args=tuple(cmd), returncode=0, stdout="", stderr="")

    with (
        caplog.at_level("WARNING"),
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run),
    ):
        manager.remove_stale_agent_containers("case-1")

    expected_marker = "OPENCLAW_STALE_SANDBOX_LIST_FAILED" if fail_step == "ps" else "OPENCLAW_STALE_SANDBOX_REMOVE_FAILED"
    assert expected_marker in caplog.text


# ---------------------------------------------------------------------------
# adapter.py hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "problem"),
    [
        ("settings", "missing"),
        ("settings", "directory"),
        ("adapter", "missing"),
        ("adapter", "directory"),
        ("env", "missing"),
        ("env", "directory"),
        ("state", "directory"),
    ],
)
def test_prepare_rejects_bad_base_config_before_workspace_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, problem: str
) -> None:
    workspace = tmp_path / "workspace"
    marker = workspace / "repo" / "edit"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"previous run")
    config = tmp_path / "state" / "openclaw.json"
    if problem == "directory":
        config.mkdir(parents=True)
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(config.parent))
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(config) if source == "env" else "")
    settings = _make_settings(tmp_path, base_config=config if source == "settings" else None)
    adapter = OpenClawAdapter(
        base_config_path=config if source == "adapter" else None, profile_link_root=tmp_path / "links"
    )

    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace),
        patch("swe_runner.run.workspace.docker.run_command", return_value=CommandResult(("docker",), 0, "", "")) as run,
        patch("swe_runner.run.workspace.docker.install_repo_exclude_rules"),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", return_value="abc123"),
        pytest.raises(AgentEnvironmentError, match="not found" if problem == "missing" else "not a file"),
    ):
        adapter.prepare(_make_instance(), settings)
    assert marker.read_bytes() == b"previous run"
    run.assert_not_called()


def test_profile_install_rechecks_explicit_config_after_preflight(tmp_path: Path) -> None:
    config = tmp_path / "base.json"
    config.write_text("{}", encoding="utf-8")
    manager = OpenClawCaseProfileManager(
        output_dir=tmp_path / "run", base_config_path=config, profile_link_root=tmp_path / "links"
    )
    assert manager.resolve_base_config_path() == config
    config.unlink()
    with pytest.raises(AgentEnvironmentError, match="base config not found"):
        manager.prepare("case-1")
    assert not (tmp_path / "links").exists()


def test_prepare_rejects_mutually_exclusive_prompt_flags_before_touching_docker_or_workspace(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    marker = root / "repo" / "keep.txt"
    marker.parent.mkdir(parents=True)
    marker.write_text("existing workspace", encoding="utf-8")

    settings = _make_settings(tmp_path)
    settings.agent.use_skill = True
    settings.agent.per_case_prompt = True

    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image") as mock_prepare_ws,
        pytest.raises(RuntimeError, match="only one prompt guidance mode"),
    ):
        OpenClawAdapter().prepare(_make_instance(), settings)

    mock_prepare_ws.assert_not_called()
    assert marker.read_text(encoding="utf-8") == "existing workspace"


@pytest.mark.parametrize(
    "boundary",
    ["get_git_revision", "profile_prepare", "sandbox_configure", "run_artifacts", "prepared_run"],
)
@pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
def test_prepare_rolls_back_owned_resources_in_reverse_order(
    tmp_path: Path, boundary: str, error_type: type[BaseException]
) -> None:
    workspace_root = tmp_path / "workspace"
    work_dir = workspace_root / "repo"
    profile_dir = tmp_path / "run" / "openclaw-profiles" / "django__django-13448"
    profile = OpenClawCaseProfile(
        name="swebench-django__django-13448-12345678",
        directory=profile_dir,
        config_path=profile_dir / "openclaw.json",
        link_path=tmp_path / "home" / ".openclaw-swebench-django__django-13448-12345678",
    )
    events: list[str] = []
    error = error_type(f"fail at {boundary}")

    def fake_prepare_workspace(*args: object, **kwargs: object) -> Path:
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "checked_out.txt").write_text("data", encoding="utf-8")
        return work_dir

    mock_profile_mgr = MagicMock()
    mock_profile_mgr.prepare.side_effect = error if boundary == "profile_prepare" else (lambda *a, **kw: profile)
    mock_profile_mgr.cleanup_link.side_effect = lambda p: events.append("remove_profile_link")

    mock_sandbox_mgr = MagicMock()
    mock_sandbox_mgr.configure.side_effect = error if boundary == "sandbox_configure" else None
    mock_sandbox_mgr.remove_agent_containers.side_effect = lambda agent_id: events.append("remove_sandbox")

    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", side_effect=fake_prepare_workspace),
        patch(
            "swe_runner.agents.openclaw.adapter.get_git_revision",
            side_effect=error if boundary == "get_git_revision" else (lambda _wd: "base-rev"),
        ),
        patch("swe_runner.agents.openclaw.adapter.OpenClawCaseProfileManager", return_value=mock_profile_mgr),
        patch("swe_runner.agents.openclaw.adapter.OpenClawSandboxManager", return_value=mock_sandbox_mgr),
        patch(
            "swe_runner.agents.openclaw.adapter.RunArtifacts",
            side_effect=error if boundary == "run_artifacts" else MagicMock(),
        ),
        patch(
            "swe_runner.agents.openclaw.adapter.PreparedAgentRun",
            side_effect=error if boundary == "prepared_run" else MagicMock(),
        ),
        pytest.raises(error_type) as caught,
    ):
        OpenClawAdapter().prepare(_make_instance(), _make_settings(tmp_path))

    assert caught.value is error
    assert not workspace_root.exists()
    if boundary in {"get_git_revision", "profile_prepare"}:
        assert events == []
    else:
        assert events == ["remove_sandbox", "remove_profile_link"]


@pytest.mark.parametrize("primary_type", [RuntimeError, KeyboardInterrupt])
@pytest.mark.parametrize("cleanup_error_type", [RuntimeError, KeyboardInterrupt, SystemExit])
def test_prepare_rollback_isolates_callback_and_logging_failures(
    tmp_path: Path, primary_type: type[BaseException], cleanup_error_type: type[BaseException]
) -> None:
    workspace_root = tmp_path / "workspace"
    work_dir = workspace_root / "repo"
    profile_dir = tmp_path / "run" / "openclaw-profiles" / "django__django-13448"
    profile = OpenClawCaseProfile(
        name="swebench-django__django-13448-12345678",
        directory=profile_dir,
        config_path=profile_dir / "openclaw.json",
        link_path=tmp_path / "home" / ".openclaw-swebench-django__django-13448-12345678",
    )
    primary = primary_type("primary configure failure")
    events: list[str] = []

    def fake_prepare_workspace(*args: object, **kwargs: object) -> Path:
        work_dir.mkdir(parents=True, exist_ok=True)
        return work_dir

    mock_profile_mgr = MagicMock()
    mock_profile_mgr.prepare.return_value = profile

    def fail_link_cleanup(_profile: OpenClawCaseProfile) -> None:
        events.append("remove_profile_link")
        raise cleanup_error_type("link cleanup failed")

    mock_profile_mgr.cleanup_link.side_effect = fail_link_cleanup

    mock_sandbox_mgr = MagicMock()
    mock_sandbox_mgr.configure.side_effect = primary

    def fail_sandbox_cleanup(_agent_id: str) -> None:
        events.append("remove_sandbox")
        raise cleanup_error_type("sandbox cleanup failed")

    mock_sandbox_mgr.remove_agent_containers.side_effect = fail_sandbox_cleanup

    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", side_effect=fake_prepare_workspace),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", return_value="base-rev"),
        patch("swe_runner.agents.openclaw.adapter.OpenClawCaseProfileManager", return_value=mock_profile_mgr),
        patch("swe_runner.agents.openclaw.adapter.OpenClawSandboxManager", return_value=mock_sandbox_mgr),
        patch("swe_runner.agents.openclaw.adapter.logger.exception", side_effect=OSError("logging broken")),
        pytest.raises(primary_type) as caught,
    ):
        OpenClawAdapter().prepare(_make_instance(), _make_settings(tmp_path))

    assert caught.value is primary
    assert events == ["remove_sandbox", "remove_profile_link"]
    assert not workspace_root.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation requires platform privileges")
@pytest.mark.parametrize("failure_mode", ["invalid_config", "missing_headroom"])
def test_prepare_redo_preserves_prior_profile_when_staged_validation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str
) -> None:
    base_config = tmp_path / "base-openclaw.json"
    base_config.write_text('{"agents": {"list": [{"id": "main"}]}}', encoding="utf-8")
    workspace_root = tmp_path / "workspace"
    openclaw_workspace_root = workspace_root / "openclaw-workspace"
    work_dir = workspace_root / "repo"
    link_root = tmp_path / "home"
    link_root.mkdir()

    def fake_prepare_workspace(*args: object, **kwargs: object) -> Path:
        work_dir.mkdir(parents=True, exist_ok=True)
        return work_dir

    def fake_run(cmd: list[str], **kwargs: object) -> CommandResult:
        if cmd[:5] == ["openclaw", "--profile", cmd[2], "sandbox", "explain"]:
            return CommandResult(
                args=tuple(cmd),
                returncode=0,
                stdout=json.dumps({"sandbox": {"workspaceRoot": str(openclaw_workspace_root)}}),
                stderr="",
            )
        return CommandResult(args=tuple(cmd), returncode=0, stdout="", stderr="")

    agent = OpenClawAdapter(base_config_path=base_config, profile_link_root=link_root)
    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", side_effect=fake_prepare_workspace),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", return_value="base-rev"),
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run),
    ):
        first = agent.prepare(_make_instance(), _make_settings(tmp_path))
        profile_dir = Path(first.metadata["openclaw_profile_dir"])
        transcript = profile_dir / "agents" / "main" / "sessions" / "history.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_bytes(b'{"role":"assistant","content":"prior run transcript"}\n')
        first.cleanup()

    if failure_mode == "invalid_config":
        base_config.write_text('{"agents": "broken"}', encoding="utf-8")
        redo_settings = _make_settings(tmp_path)
        expected_match = "agents must be an object"
    else:
        monkeypatch.setattr(
            "swe_runner.agents.openclaw.sandbox._HOST_OPENCLAW_EXTENSIONS_DIR",
            tmp_path / "absent-extensions",
        )
        redo_settings = _make_settings(tmp_path, headroom=True)
        expected_match = "--headroom"

    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", side_effect=fake_prepare_workspace),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", return_value="base-rev"),
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run),
        pytest.raises(RuntimeError, match=expected_match),
    ):
        agent.prepare(_make_instance(), redo_settings)

    assert transcript.read_bytes() == b'{"role":"assistant","content":"prior run transcript"}\n'
    assert not workspace_root.exists()
