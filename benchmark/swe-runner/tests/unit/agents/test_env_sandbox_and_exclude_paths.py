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

"""Path and control-character validation tests for env checks, OpenClaw profile/sandbox, and repo excludes."""

from __future__ import annotations

import json
import os
import stat
from collections import namedtuple
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from swe_runner.agents import (
    AGENT_DESCRIPTOR_REGISTRY,
    AgentDescriptor,
    AgentEnvironmentError,
    register_agent_descriptor,
)
from swe_runner.agents.env_checks import check_agent_binary, check_disk_space
from swe_runner.agents.openclaw.profile import OpenClawCaseProfileManager
from swe_runner.agents.openclaw.sandbox import (
    OpenClawSandboxManager,
    OpenClawSandboxSpec,
    validate_staged_openclaw_profile,
)
from swe_runner.common.commands import CommandResult
from swe_runner.run.workspace.patch_policy import REPO_EXCLUDE_RULES
from swe_runner.run.workspace.repo_excludes import install_repo_exclude_rules

_INVALID_PATHS: tuple[str, ...] = ("", "   ", "bad\x00p", "bad\np", "bad\x7fp", "bad\u0085p", "bad\u009bp")


def _set_home_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for key in ("USERPROFILE", "HOMEPATH") if os.name == "nt" else ("HOME",):
        monkeypatch.setenv(key, value)


def _trailing_sep_variants(path_str: str) -> list[str]:
    return [f"{path_str}{sep}" for sep in (os.sep, os.altsep) if sep]


def _fake_symlink_lstat(target: Path) -> Callable[..., object]:
    real_lstat = os.lstat

    def _lstat(path: object, *args: object, **kwargs: object) -> object:
        if Path(os.fsdecode(path)) == target:  # type: ignore[arg-type]
            return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)
        return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

    return _lstat


def test_env_checks_validate_control_chars_ancestors_and_broken_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "   ")
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")

    bad_paths: list[Path | str] = [
        *_INVALID_PATHS,
        "~/disk",
        blocker / "child",
        *_trailing_sep_variants(str(blocker)),
    ]
    with patch("shutil.disk_usage") as mock_usage:
        for bad in bad_paths:
            with pytest.raises(AgentEnvironmentError):
                check_disk_space(min_gb=1.0, path=bad)
        broken = tmp_path / "broken-link"
        with (
            patch("os.lstat", side_effect=_fake_symlink_lstat(broken)),
            pytest.raises(AgentEnvironmentError, match="broken symlink"),
        ):
            check_disk_space(min_gb=1.0, path=broken)
        mock_usage.assert_not_called()

    DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
    probed: list[str] = []

    def fake_disk_usage(path: str) -> object:
        probed.append(path)
        return DiskUsage(10**11, 0, 10**11)

    with patch("shutil.disk_usage", side_effect=fake_disk_usage):
        check_disk_space(min_gb=1.0, path="./~/future")
    assert len(probed) == 1 and Path(probed[0]).resolve() == tmp_path.resolve()

    for bad_bin in ("cli\n", "cli\u0085", "cli\u009b"):
        register_agent_descriptor(AgentDescriptor(name="cc-bin-agent", required_binaries=(bad_bin,)))
        try:
            with (
                patch("shutil.which") as mock_which,
                pytest.raises(AgentEnvironmentError, match="Invalid required binary name"),
            ):
                check_agent_binary("cc-bin-agent")
            mock_which.assert_not_called()
        finally:
            AGENT_DESCRIPTOR_REGISTRY.pop("cc-bin-agent", None)


def test_profile_manager_rejects_non_directory_and_broken_symlink_paths(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    valid_dir = tmp_path / "valid"
    valid_dir.mkdir()
    broken = tmp_path / "broken-profile-root"

    for bad in (blocker, blocker / "sub"):
        with pytest.raises(AgentEnvironmentError, match="Invalid OpenClaw output directory"):
            OpenClawCaseProfileManager(output_dir=bad, profile_link_root=valid_dir)
        with pytest.raises(AgentEnvironmentError, match="Invalid OpenClaw profile link root"):
            OpenClawCaseProfileManager(output_dir=valid_dir, profile_link_root=bad)

    with patch("os.lstat", side_effect=_fake_symlink_lstat(broken)):
        with pytest.raises(AgentEnvironmentError, match="Invalid OpenClaw output directory"):
            OpenClawCaseProfileManager(output_dir=broken, profile_link_root=valid_dir)
        with pytest.raises(AgentEnvironmentError, match="Invalid OpenClaw profile link root"):
            OpenClawCaseProfileManager(output_dir=valid_dir, profile_link_root=broken)


def test_sandbox_manager_and_staged_profile_validate_paths_and_c1_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "")
    blocker, existing_dir, home_dir = tmp_path / "blocker", tmp_path / "dir", tmp_path / "home"
    blocker.write_text("file", encoding="utf-8")
    existing_dir.mkdir()
    home_dir.mkdir()

    bad_configs: list[Path | str] = [
        *_INVALID_PATHS, "~/openclaw.json", existing_dir, blocker / "openclaw.json",
        *_trailing_sep_variants(str(tmp_path / "openclaw.json")),
    ]
    for bad_cfg in bad_configs:
        with pytest.raises(ValueError):
            OpenClawSandboxManager(config_path=bad_cfg, profile="prof-1")

    for bad_profile in ("", "   ", "prof\n1", "prof\u00851", "prof\u009b1"):
        with pytest.raises(ValueError, match="profile"):
            OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile=bad_profile)

    bad_clis: list[Path | str] = [
        *_INVALID_PATHS, "~/bin/openclaw", ".", "..", existing_dir, blocker / "openclaw",
        *_trailing_sep_variants("openclaw"),
    ]
    for bad_cli in bad_clis:
        with pytest.raises(ValueError):
            OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1", cli_path=bad_cli)

    bad_staged_dirs: list[Path | str] = [*_INVALID_PATHS, "~/staged", blocker, blocker / "sub"]
    for bad_staged in bad_staged_dirs:
        with pytest.raises(ValueError):
            validate_staged_openclaw_profile(bad_staged)

    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1")
    with patch("swe_runner.agents.openclaw.sandbox.run_command") as mock_run:
        for bad_id in ("", "   ", "agent\u00851", "agent\u009b1"):
            with pytest.raises(RuntimeError, match="agent_id"):
                manager.remove_agent_containers(bad_id)
            manager.remove_stale_agent_containers(bad_id)
        for bad_spec in (
            OpenClawSandboxSpec("agent\u009b1", "img:latest", tmp_path / "ws", existing_dir),
            OpenClawSandboxSpec("agent-1", "img\u0085:latest", tmp_path / "ws", existing_dir),
            OpenClawSandboxSpec("agent-1", "img:latest", blocker, existing_dir),
            OpenClawSandboxSpec("agent-1", "img:latest", blocker / "ws", existing_dir),
            OpenClawSandboxSpec("agent-1", "img:latest", tmp_path / "ws", blocker),
        ):
            with pytest.raises((RuntimeError, ValueError)):
                manager.configure(bad_spec)
        mock_run.assert_not_called()

    _set_home_env(monkeypatch, str(home_dir))
    anchored_mgr = OpenClawSandboxManager(
        config_path="./~/cfg.json", profile="prof-1", cli_path="./~/bin/openclaw"
    )
    assert anchored_mgr._config_path == tmp_path / "~" / "cfg.json"
    assert anchored_mgr._cli_path == str(tmp_path / "~" / "bin" / "openclaw")

    home_mgr = OpenClawSandboxManager(
        config_path="~/cfg.json", profile="prof-1", cli_path="~/bin/openclaw"
    )
    assert home_mgr._config_path == home_dir / "cfg.json"
    assert home_mgr._cli_path == str(home_dir / "bin" / "openclaw")

    staged = tmp_path / "~" / "staged"
    staged.mkdir(parents=True)
    (staged / "openclaw.json").write_text(json.dumps({"agents": {"list": []}}), encoding="utf-8")
    validate_staged_openclaw_profile("./~/staged")

    testbed = tmp_path / "~" / "repo"
    testbed.mkdir(parents=True)
    ws_expected = tmp_path / "~" / "ws"
    cfg = tmp_path / "run-openclaw.json"
    cfg.write_text(json.dumps({"agents": {"list": []}}), encoding="utf-8")
    spec = OpenClawSandboxSpec("agent-1", "img:latest", "./~/ws", "./~/repo")

    def fake_run(cmd: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        if "explain" in cmd:
            return CommandResult(tuple(cmd), 0, json.dumps({"sandbox": {"workspaceRoot": str(ws_expected)}}), "")
        return CommandResult(tuple(cmd), 0, "", "")

    with patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run):
        OpenClawSandboxManager(config_path=cfg, profile="prof-1").configure(spec)
    assert ws_expected.is_dir()


def test_repo_excludes_validates_inputs_and_rejects_symlink_exclude_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "")
    blocker, home_dir = tmp_path / "blocker", tmp_path / "home"
    blocker.write_text("file", encoding="utf-8")
    home_dir.mkdir()

    for bad_id in ("", "   ", "inst\n1", "inst\u00851"):
        with pytest.raises(ValueError, match="instance_id"):
            install_repo_exclude_rules(tmp_path, instance_id=bad_id)

    bad_repos: list[Path | str] = [*_INVALID_PATHS, "~/repo", blocker, blocker / "repo"]
    for bad_repo in bad_repos:
        with pytest.raises(ValueError):
            install_repo_exclude_rules(bad_repo, instance_id="inst-1")

    repo_bad_info = tmp_path / "repo-bad-info"
    (repo_bad_info / ".git").mkdir(parents=True)
    (repo_bad_info / ".git" / "info").write_text("file", encoding="utf-8")
    with pytest.raises(ValueError):
        install_repo_exclude_rules(repo_bad_info, instance_id="inst-1")

    repo_dir_exclude = tmp_path / "repo-dir-exclude"
    (repo_dir_exclude / ".git" / "info" / "exclude").mkdir(parents=True)
    with pytest.raises(ValueError):
        install_repo_exclude_rules(repo_dir_exclude, instance_id="inst-1")

    repo_link = tmp_path / "repo-link"
    (repo_link / ".git" / "info").mkdir(parents=True)
    exclude_link = repo_link / ".git" / "info" / "exclude"
    with (
        patch("os.lstat", side_effect=_fake_symlink_lstat(exclude_link)),
        pytest.raises(ValueError, match="symlink"),
    ):
        install_repo_exclude_rules(repo_link, instance_id="inst-1")
    assert not exclude_link.exists()

    _set_home_env(monkeypatch, str(home_dir))
    spaced_name = " spaced repo" if os.name == "nt" else " spaced repo "
    for raw, target_dir in (
        ("~/home-repo", home_dir / "home-repo"),
        ("./~/anchored-repo", tmp_path / "~" / "anchored-repo"),
        (spaced_name, tmp_path / spaced_name),
    ):
        (target_dir / ".git").mkdir(parents=True)
        install_repo_exclude_rules(raw, instance_id="inst-1")
        written = (target_dir / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        assert all(rule in written for rule in REPO_EXCLUDE_RULES)
