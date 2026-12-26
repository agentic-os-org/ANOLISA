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

"""Path validation regression tests for commands, git, patches, dataset, and session APIs."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.common.commands import CommandResult, run_command
from swe_runner.common.models import AgentConfig, DatasetConfig, OutputConfig, Settings, SWEInstance
from swe_runner.common.path_validation import resolve_filesystem_path
from swe_runner.run.dataset import load_dataset
from swe_runner.run.session import RunSession
from swe_runner.run.workspace.git import (
    cached_diff,
    get_git_revision,
    get_git_status_porcelain,
    run_git,
    stage_all,
)
from swe_runner.run.workspace.patches import extract_patch

_INVALID_PATHS: tuple[str, ...] = ("", "   ", "bad\x00p", "bad\np", "bad\x7fp", "bad\u0085p")


def _set_home_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for key in ("USERPROFILE", "HOMEPATH") if os.name == "nt" else ("HOME",):
        monkeypatch.setenv(key, value)


def test_run_command_and_git_patch_helpers_validate_paths_before_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "   ")
    blocker, home_dir = tmp_path / "blocker", tmp_path / "home"
    blocker.write_text("file", encoding="utf-8")
    home_dir.mkdir()
    bad_dirs: tuple[Path | str, ...] = (*_INVALID_PATHS, Path("   "), "~/work", blocker, blocker / "nested")

    with patch("swe_runner.common.commands.subprocess.run") as mock_sub:
        for bad in bad_dirs:
            for preserve in (False, True):
                with pytest.raises(ValueError):
                    run_command(["echo", "hi"], cwd=bad, preserve_newlines=preserve)
        mock_sub.assert_not_called()
        mock_sub.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
        run_command(["echo", "hi"], cwd="./~/anchored")
        assert mock_sub.call_args.kwargs["cwd"] == str(tmp_path / "~" / "anchored")
        run_command(["echo", "hi"], cwd=" spaced dir ")
        assert mock_sub.call_args.kwargs["cwd"] == " spaced dir "
        _set_home_env(monkeypatch, str(home_dir))
        mock_sub.return_value = MagicMock(returncode=0, stdout=b"ok", stderr=b"")
        run_command(["echo", "hi"], cwd="~/repo", preserve_newlines=True)
        assert mock_sub.call_args.kwargs["cwd"] == home_dir / "repo"

    _set_home_env(monkeypatch, "")
    with patch("swe_runner.run.workspace.git.run_command") as mock_git:
        for bad in bad_dirs:
            for call in (
                lambda p=bad: run_git(["status"], work_dir=p),
                lambda p=bad: get_git_revision(p),
                lambda p=bad: get_git_status_porcelain(p),
                lambda p=bad: stage_all(p),
                lambda p=bad: cached_diff(p),
                lambda p=bad: extract_patch(p, instance_id="demo__1"),
            ):
                with pytest.raises(ValueError):
                    call()
        mock_git.assert_not_called()
        assert get_git_revision(None) is None and extract_patch(None) is None
        mock_git.return_value = CommandResult(args=(), returncode=0, stdout="", stderr="")
        _set_home_env(monkeypatch, str(home_dir))
        for raw, expected in (
            ("./~/anchored-repo", str(tmp_path / "~" / "anchored-repo")),
            (" spaced repo ", " spaced repo "),
            ("~/repo", str(home_dir / "repo")),
        ):
            run_git(["status"], work_dir=raw)
            assert mock_git.call_args.args[0][:3] == ("git", "-C", expected)


def test_load_dataset_validates_paths_and_control_chars_before_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "   ")
    blocker, home_dir = tmp_path / "blocker.json", tmp_path / "home"
    blocker.write_text("[]", encoding="utf-8")
    home_dir.mkdir()
    bad_subsets = (*_INVALID_PATHS, "~/ds.json", f"{blocker}{os.sep}", str(blocker / "nested.json"))

    with patch("swe_runner.run.dataset.hf_datasets.load_dataset") as mock_load:
        for bad_split in _INVALID_PATHS:
            with pytest.raises(ValueError, match="Dataset split"):
                load_dataset(DatasetConfig.model_construct(subset="lite", split=bad_split))
        for bad_subset in bad_subsets:
            with pytest.raises(ValueError):
                load_dataset(DatasetConfig.model_construct(subset=bad_subset, split="test"))
        mock_load.assert_not_called()
        mock_load.return_value = []
        _set_home_env(monkeypatch, str(home_dir))
        for raw, expected in (
            ("org/my~dataset", "org/my~dataset"),
            ("./~/local_ds", str(tmp_path / "~" / "local_ds")),
            (" spaced.json ", " spaced.json "),
            ("~/ds_dir", str(home_dir / "ds_dir")),
        ):
            mock_load.reset_mock()
            assert load_dataset(DatasetConfig.model_construct(subset=raw, split="test")) == []
            mock_load.assert_called_once_with(expected, split="test")

    monkeypatch.setattr("swe_runner.common.path_validation.os.sep", "/")
    monkeypatch.setattr("swe_runner.common.path_validation.os.altsep", None)
    assert resolve_filesystem_path("cases\\", label="dataset subset") == Path("cases\\")
    with pytest.raises(ValueError, match="must be a directory"):
        resolve_filesystem_path(f"{blocker}/", label="dataset subset")


def test_run_session_validates_paths_before_env_check_and_dataset_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "")
    blocker, existing_dir, home_dir = tmp_path / "blocker", tmp_path / "dir-entry", tmp_path / "home"
    blocker.write_text("x", encoding="utf-8")
    existing_dir.mkdir()
    home_dir.mkdir()
    bad_dirs: tuple[Any, ...] = (*_INVALID_PATHS, "~/out", blocker, blocker / "nested")
    bad_files: tuple[Any, ...] = (*_INVALID_PATHS, "~/cfg.json", existing_dir, f"{blocker}{os.sep}", blocker / "c")
    ok_out, ds_cfg = OutputConfig(output_dir=tmp_path / "ok-out"), DatasetConfig(subset="lite", split="test")

    with (
        patch("swe_runner.run.session.check_agent_environment") as mock_env,
        patch("swe_runner.run.session.load_dataset", return_value=[]) as mock_ds,
        patch("swe_runner.run.session.get_agent", return_value=MagicMock()),
    ):
        for bad_out in bad_dirs:
            s = Settings.model_construct(
                agent=AgentConfig(name="cosh"), dataset=ds_cfg,
                output=OutputConfig.model_construct(output_dir=cast(Any, bad_out)),
            )
            with pytest.raises(ValueError):
                RunSession(s).execute()
        for bad_dir in bad_dirs:
            for cfg in (
                AgentConfig.model_construct(name="cosh", skills_dir=cast(Any, bad_dir)),
                AgentConfig.model_construct(name="cosh", prompts_dir=cast(Any, bad_dir)),
            ):
                with pytest.raises(ValueError):
                    RunSession(Settings.model_construct(agent=cfg, dataset=ds_cfg, output=ok_out)).execute()
        for bad_cfg in bad_files:
            cfg = AgentConfig.model_construct(name="openclaw", base_config=cast(Any, bad_cfg))
            with pytest.raises(ValueError):
                RunSession(Settings.model_construct(agent=cfg, dataset=ds_cfg, output=ok_out)).execute()
        mock_env.assert_not_called()
        mock_ds.assert_not_called()

        _set_home_env(monkeypatch, str(home_dir))
        mock_ds.return_value = [
            SWEInstance(
                instance_id="demo__1", repo="org/repo", version="1.0", base_commit="abc123",
                problem_statement="Fix bug", patch="", test_patch="",
            )
        ]
        settings = Settings.model_construct(
            agent=AgentConfig.model_construct(
                name="openclaw", base_config=cast(Any, "~/base.json"), skills_dir=cast(Any, "./~/skills")
            ),
            dataset=ds_cfg,
            output=OutputConfig.model_construct(output_dir=cast(Any, "~/runs")),
        )
        with patch("swe_runner.run.session.Orchestrator") as mock_orch:
            mock_orch.return_value.run_batch.return_value = []
            assert RunSession(settings).execute().total == 0
        mock_env.assert_called_once_with("openclaw", disk_path=home_dir / "runs")
        passed = mock_orch.call_args.args[1]
        assert (passed.output.output_dir, passed.agent.base_config, passed.agent.skills_dir) == (
            home_dir / "runs", home_dir / "base.json", tmp_path / "~" / "skills",
        )
