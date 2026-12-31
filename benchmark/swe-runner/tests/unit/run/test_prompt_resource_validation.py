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

"""Regression tests for prompt resource path, control-char, and containment checks."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.common.models import SWEInstance
from swe_runner.run.prompting import prompt_resources as pr
from swe_runner.run.prompting.prompts import build_prompt


def test_control_chars_blank_and_non_dir_paths_rejected(tmp_path: Path) -> None:
    inst = SWEInstance(
        instance_id="django__django-1234", repo="django/django", version="3.2",
        base_commit="abc123", problem_statement="Fix", patch="", test_patch="",
    )
    for bad_id in ("", "   ", " id ", "bad\nid", "bad\x7fid", "bad\x85id", "../escape"):
        with pytest.raises(ValueError, match="Invalid instance_id"):
            pr.resolve_custom_prompt_path(bad_id, tmp_path)
        with pytest.raises(ValueError, match="Invalid instance_id"):
            pr.validate_prompt_resources(bad_id)
        with pytest.raises(ValueError, match="Invalid instance_id"):
            build_prompt(inst.model_copy(update={"instance_id": bad_id}), Path("/testbed"), "swe-container")
    for bad_workdir in (Path("/bad\x7fdir"), Path("/bad\x85dir")):
        with pytest.raises(ValueError, match="work_dir"):
            build_prompt(inst, bad_workdir, "swe-container")
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    for bad_dir in ("", "   ", "dir\x00x", "dir\nx", "dir\x7fx", "dir\x85x", blocker, blocker / "nested"):
        with pytest.raises(ValueError, match="skills_dir"):
            pr.resolve_builtin_skill_path(bad_dir)
        with pytest.raises(ValueError, match="prompts_dir"):
            pr.resolve_custom_prompt_path("case_ok", bad_dir)


def test_home_expansion_relative_tilde_spaces_and_symlink_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert pr.resolve_builtin_skill_path(" my skills ") == Path(" my skills ") / pr.SKILL_NAME / "SKILL.md"
    assert pr.resolve_custom_prompt_path("case_ok", " my prompts ") == Path(" my prompts ") / "case_ok"

    home = tmp_path / "home"
    (home / "skills" / pr.SKILL_NAME).mkdir(parents=True)
    (home / "skills" / pr.SKILL_NAME / "SKILL.md").write_text("# home skill", encoding="utf-8")
    (home / "prompts").mkdir()
    (home / "prompts" / "case_home").write_text("home prompt", encoding="utf-8")
    for k in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(k, str(home))
    monkeypatch.chdir(tmp_path)
    assert pr.load_builtin_skill_text(skills_dir="~/skills") == "# home skill"
    assert pr.load_custom_prompt("case_home", prompts_dir="~/prompts") == "home prompt"
    assert pr.resolve_builtin_skill_path("./~/skills").expanduser() == tmp_path / "~" / "skills" / pr.SKILL_NAME / "SKILL.md"
    for k in ("HOME", "USERPROFILE", "HOMEPATH"):
        monkeypatch.setenv(k, "   ")
    with pytest.raises(ValueError, match="home directory"):
        pr.resolve_builtin_skill_path("~/skills")
    with pytest.raises(ValueError, match="home directory"):
        pr.resolve_custom_prompt_path("case_ok", "~/prompts")
    skills_dir, outside = tmp_path / "skills", tmp_path / "outside.md"
    (skills_dir / pr.SKILL_NAME).mkdir(parents=True)
    for targets in ([skills_dir, skills_dir / pr.SKILL_NAME, outside], [skills_dir, tmp_path / "out", outside]):
        with patch.object(Path, "resolve", side_effect=targets), pytest.raises(ValueError, match="escapes"):
            pr.load_optional_builtin_skill_text(skills_dir=skills_dir)
