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


@pytest.fixture
def guidance_case() -> SWEInstance:
    return SWEInstance(
        instance_id="project__repo-42",
        repo="project/repo",
        version="1.0",
        base_commit="abc123",
        problem_statement="Keep the original task.",
        patch="",
        test_patch="",
    )


def test_cosh_escapes_nul_in_guidance_section(tmp_path: Path, guidance_case: SWEInstance) -> None:
    prompt_file = tmp_path / guidance_case.instance_id
    for data, expected in (
        (b"before\x00after", "before\\x00after"),
        (b"\x00tail", "\\x00tail"),
        (b"head\x00", "head\\x00"),
        (b"\xef\xbb\xbf\x00\n", "\\x00"),
    ):
        prompt_file.write_bytes(data)
        actual = build_prompt(
            guidance_case,
            Path("/testbed"),
            "swe-container",
            use_per_case_prompt=True,
            prompts_dir=tmp_path,
        )
        assert f"<custom_instructions>\n\n{expected}\n\n</custom_instructions>" in actual, data
        assert "\x00" not in actual
        assert prompt_file.read_bytes() == data


def test_cosh_skill_guidance_requires_readable_skill(tmp_path: Path, guidance_case: SWEInstance) -> None:
    skill = tmp_path / pr.SKILL_NAME / "SKILL.md"
    skill.parent.mkdir()
    for data, expected in (
        (b"Review\x00tests", True),
        (b"\xef\xbb\xbfReview tests", True),
        (b"Review tests\x00", True),
        (b"Review \xff tests", False),
    ):
        skill.write_bytes(data)
        prompt = build_prompt(
            guidance_case,
            Path("/testbed"),
            "swe-container",
            use_skill=True,
            skills_dir=tmp_path,
        )
        assert (f"Use the `{pr.SKILL_NAME}` skill" in prompt) is expected
        assert guidance_case.problem_statement in prompt


def test_prompt_diagnostic_distinguishes_empty_and_unusable_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger=pr.__name__)
    for data, event in (
        (b"\xef\xbb\xbf \n", "CUSTOM_PROMPT_EMPTY"),
        (b"\xff", "CUSTOM_PROMPT_LOAD_FAILED"),
    ):
        caplog.clear()
        (tmp_path / "case").write_bytes(data)
        assert pr.load_custom_prompt("case", prompts_dir=tmp_path) is None
        assert len(caplog.messages) == 1
        assert caplog.messages[0].startswith(f"{event} instance=case ")
        assert "private fragment" not in caplog.text
    caplog.clear()
    (tmp_path / "case").write_bytes(b"private fragment\x00")
    assert pr.load_custom_prompt("case", prompts_dir=tmp_path) == "private fragment\x00"
    assert caplog.messages[0].startswith("CUSTOM_PROMPT_LOADED instance=case ")
    assert "private fragment" not in caplog.text


def test_skill_diagnostic_identifies_the_file_without_quoting_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    skill = tmp_path / pr.SKILL_NAME / "SKILL.md"
    skill.parent.mkdir()
    for data in (b"private fragment\xff", b"\xffprivate fragment"):
        caplog.clear()
        skill.write_bytes(data)
        assert pr.load_optional_builtin_skill_text(skills_dir=tmp_path) is None
        assert len(caplog.messages) == 1
        assert f"BUILTIN_SKILL_UNAVAILABLE file={skill}" in caplog.text
        assert "private fragment" not in caplog.text
    caplog.clear()
    skill.write_bytes(b"private fragment\x00")
    assert pr.load_optional_builtin_skill_text(skills_dir=tmp_path) == "private fragment\x00"
    assert caplog.messages == []


def test_path_validation_defers_content_checks_until_load(tmp_path: Path) -> None:
    prompt = tmp_path / "case"
    skill = tmp_path / pr.SKILL_NAME / "SKILL.md"
    skill.parent.mkdir()
    for resource in (prompt, skill):
        resource.write_bytes(b"bad\xfftext")
    with patch.object(Path, "read_text", side_effect=AssertionError("unexpected read")):
        pr.validate_prompt_resources("case", use_per_case_prompt=True, prompts_dir=tmp_path)
        pr.validate_prompt_resources("case", use_skill=True, skills_dir=tmp_path)
    assert pr.load_custom_prompt("case", prompts_dir=tmp_path) is None
    assert not pr.builtin_skill_available(skills_dir=tmp_path)
