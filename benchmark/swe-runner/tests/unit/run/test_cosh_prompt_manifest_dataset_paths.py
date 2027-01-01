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

"""Regression tests for cosh, prompt resource, input manifest, and dataset path checks."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from swe_runner.agents import PreparedAgentRun
from swe_runner.agents.cosh.adapter import CoshAdapter
from swe_runner.common import path_validation
from swe_runner.common.models import AgentConfig, DatasetConfig, Settings, SWEInstance
from swe_runner.common.path_validation import NonDirectoryPathError
from swe_runner.run.dataset import load_dataset
from swe_runner.run.io import input_manifest as im
from swe_runner.run.prompting import prompt_resources as pr


def _set_home_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    for key in ("USERPROFILE", "HOMEPATH", "HOME"):
        monkeypatch.setenv(key, value)


def _fake_symlink_lstat(target: Path) -> Callable[..., object]:
    real_lstat = os.lstat

    def _lstat(path: object, *args: object, **kwargs: object) -> object:
        if Path(os.fsdecode(path)) == target:  # type: ignore[arg-type]
            return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)
        return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

    return _lstat


def test_cosh_adapter_rejects_dir_syntax_and_cc_while_preserving_bare_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _set_home_env(monkeypatch, "   ")
    for cc_only in ("\t", "\n", "\u0085", "\u009b"):
        with pytest.raises(ValueError, match="control characters"):
            CoshAdapter(cosh_path=cc_only)
    for bad in ("", "   ", ".", "..", "~", "~/bin/cosh", f"bin{os.sep}", f"bin{os.sep}.", f"bin{os.sep}.."):
        with pytest.raises(ValueError):
            CoshAdapter(cosh_path=bad)
    home = tmp_path / "home"
    home.mkdir()
    _set_home_env(monkeypatch, str(home))
    assert CoshAdapter("cosh")._cosh_path == "cosh"
    assert CoshAdapter(" my cosh ")._cosh_path == " my cosh "
    assert CoshAdapter(f".{os.sep}bin{os.sep} my cosh ")._cosh_path == f".{os.sep}bin{os.sep} my cosh "
    assert CoshAdapter("./~/cosh")._cosh_path == str(tmp_path / "~" / "cosh")
    assert CoshAdapter("~/bin/cosh")._cosh_path == str(home / "bin" / "cosh")


def test_prompt_resources_validate_skill_subdir_and_file_targets_up_front(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for cc_only in ("\t", "\n", "\u0085", "\u009b"):
        with pytest.raises(ValueError, match="control characters"):
            pr.resolve_builtin_skill_path(cc_only)
        with pytest.raises(ValueError, match="control characters"):
            pr.resolve_custom_prompt_path("case-1", cc_only)

    skills_file = tmp_path / "skills-file-subdir"
    skills_file.mkdir()
    (skills_file / pr.SKILL_NAME).write_text("not a dir", encoding="utf-8")
    with pytest.raises(ValueError):
        pr.resolve_builtin_skill_path(skills_file)
    with pytest.raises(ValueError):
        pr.validate_prompt_resources("case-1", use_skill=True, skills_dir=skills_file)

    skills_dir_target = tmp_path / "skills-dir-target"
    (skills_dir_target / pr.SKILL_NAME / "SKILL.md").mkdir(parents=True)
    with pytest.raises(ValueError, match="file path"):
        pr.resolve_builtin_skill_path(skills_dir_target)

    prompts_dir_target = tmp_path / "prompts-dir-target"
    (prompts_dir_target / "case-1").mkdir(parents=True)
    with pytest.raises(ValueError, match="file path"):
        pr.resolve_custom_prompt_path("case-1", prompts_dir_target)
    with pytest.raises(ValueError, match="file path"):
        pr.validate_prompt_resources("case-1", use_per_case_prompt=True, prompts_dir=prompts_dir_target)

    missing_root = tmp_path / "empty-resources"
    missing_root.mkdir()
    assert pr.builtin_skill_available(skills_dir=missing_root) is False
    assert pr.load_custom_prompt("case-1", prompts_dir=missing_root) is None


@pytest.mark.parametrize(
    ("resource", "error"),
    [
        (pr.SKILL_NAME, NonDirectoryPathError),
        (f"{pr.SKILL_NAME}/SKILL.md", ValueError),
        ("case-1", ValueError),
    ],
)
def test_prompt_resources_reject_broken_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resource: str, error: type[ValueError]
) -> None:
    link = tmp_path / resource
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Keep the missing target inside the root so containment checks pass.
        link.symlink_to("missing", target_is_directory=resource == pr.SKILL_NAME)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Without Windows symlink privileges, fake only the validator's lstat.
        # A global patch also affects Path.resolve(), which calls readlink().
        fs = SimpleNamespace(**vars(os))
        fs.lstat = _fake_symlink_lstat(link)
        monkeypatch.setattr(path_validation, "os", fs)

    with pytest.raises(error, match="broken symlink"):
        if resource == "case-1":
            pr.resolve_custom_prompt_path(resource, tmp_path)
        else:
            pr.resolve_builtin_skill_path(tmp_path)


def test_write_input_manifest_rejects_subpath_collisions_before_building(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    instance = SWEInstance(
        instance_id="django__django-1", repo="django/django", version="4.2",
        base_commit="abc123", problem_statement="Fix issue", patch="", test_patch="",
    )
    prepared = PreparedAgentRun(
        instance=instance, settings=Settings(agent=AgentConfig(name="cosh")),
        work_dir=tmp_path, prompt="Fix issue", timeout=60, max_turns=1, base_revision="abc123",
    )
    out_root_file = tmp_path / "out-root-file"
    out_root_file.mkdir()
    (out_root_file / "input-manifests").write_text("blocker", encoding="utf-8")

    out_case_file = tmp_path / "out-case-file"
    case_path = im._manifest_path(out_case_file, instance.instance_id)
    case_path.parent.parent.mkdir(parents=True)
    case_path.parent.write_text("blocker", encoding="utf-8")

    out_target_dir = tmp_path / "out-target-dir"
    im._manifest_path(out_target_dir, instance.instance_id).mkdir(parents=True)

    with patch("swe_runner.run.io.input_manifest.build_input_manifest") as mock_build:
        for bad_out in (out_root_file, out_case_file, out_target_dir):
            with pytest.raises(ValueError):
                im.write_input_manifest(bad_out, agent_name="cosh", prepared=prepared)
        mock_build.assert_not_called()

        mock_build.return_value = {"schema_version": 1, "instance_id": instance.instance_id}
        written = im.write_input_manifest("./~/anchored-out", agent_name="cosh", prepared=prepared)
        assert written.is_file() and written.is_relative_to(tmp_path / "~" / "anchored-out")


def test_load_dataset_validates_dot_suffix_and_local_broken_symlink_subsets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "blocker").write_text("file", encoding="utf-8")
    (tmp_path / "lite").write_text("shadow", encoding="utf-8")

    with patch("swe_runner.run.dataset.hf_datasets.load_dataset", return_value=[]) as mock_load:
        for cc_only in ("\t", "\n", "\u0085", "\u009b"):
            with pytest.raises(ValueError, match="control characters"):
                load_dataset(DatasetConfig.model_construct(subset=cast(Any, cc_only), split="test"))
            with pytest.raises(ValueError, match="control characters"):
                load_dataset(DatasetConfig.model_construct(subset="lite", split=cast(Any, cc_only)))
        for bad_dot in (f"blocker{os.sep}.", f"blocker{os.sep}.."):
            with pytest.raises(NonDirectoryPathError, match="must be a directory"):
                load_dataset(DatasetConfig.model_construct(subset=bad_dot, split="test"))
        with (
            patch("os.lstat", side_effect=_fake_symlink_lstat(Path("broken-ds"))),
            pytest.raises(ValueError, match="broken symlink"),
        ):
            load_dataset(DatasetConfig.model_construct(subset="broken-ds", split="test"))
        mock_load.assert_not_called()

        for raw, expected in (("lite", "SWE-bench/SWE-bench_Lite"), ("org/my~dataset", "org/my~dataset"), (".", ".")):
            mock_load.reset_mock()
            assert load_dataset(DatasetConfig.model_construct(subset=raw, split="test")) == []
            mock_load.assert_called_once_with(expected, split="test")
