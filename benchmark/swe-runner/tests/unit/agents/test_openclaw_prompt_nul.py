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

"""NUL-byte handling for OpenClaw prompt and AGENTS.md builders."""

from __future__ import annotations

from pathlib import Path

import pytest

from swe_runner.agents.openclaw.prompts import build_openclaw_agents_text, build_openclaw_prompt
from swe_runner.common.models import SWEInstance


def _make_instance(**overrides: object) -> SWEInstance:
    values: dict[str, object] = {
        "instance_id": "django__django-12345",
        "repo": "django/django",
        "version": "3.2",
        "base_commit": "abc123",
        "problem_statement": "Fix the bug in the ORM layer",
        "patch": "diff --git a/file.py",
        "test_patch": "diff --git a/test_file.py",
    }
    values.update(overrides)
    return SWEInstance(**values)  # type: ignore[arg-type]


class TestProblemStatementNulEscaping:
    def test_nul_in_problem_statement_is_rendered_as_printable_escape(self) -> None:
        instance = _make_instance(problem_statement="alpha\x00beta\ngamma")
        prompt = build_openclaw_prompt(instance)

        assert "\x00" not in prompt
        assert "alpha\\x00beta\ngamma" in prompt
        assert "<pr_description>" in prompt and "</pr_description>" in prompt

    def test_multiple_and_edge_nul_bytes_are_all_escaped(self) -> None:
        instance = _make_instance(problem_statement="\x00leading middle\x00\x00trailing\x00")
        prompt = build_openclaw_prompt(instance)

        assert "\x00" not in prompt
        for fragment in ("\\x00leading", "middle\\x00\\x00trailing", "trailing\\x00"):
            assert fragment in prompt
        assert prompt.count("\\x00") == 4

    def test_other_whitespace_and_unicode_are_preserved_verbatim(self) -> None:
        statement = "tab\there\nnew line\r\ncarriage\u2028separator"
        instance = _make_instance(problem_statement=statement)
        prompt = build_openclaw_prompt(instance)

        for fragment in ("tab\there", "new line\r\n", "carriage\u2028separator"):
            assert fragment in prompt
        assert statement in prompt
        assert "\x00" not in prompt

    def test_literal_backslash_x00_text_is_not_double_escaped(self) -> None:
        instance = _make_instance(problem_statement=r"Keep literal \x00 text and real" + "\x00" + "nul")
        prompt = build_openclaw_prompt(instance)

        assert "\x00" not in prompt
        assert r"Keep literal \x00 text and real" + "\\x00" + "nul" in prompt
        assert prompt.count("\\x00") == 2

    def test_nul_only_problem_statement_still_produces_prompt(self) -> None:
        instance = _make_instance(problem_statement="\x00\x00")
        prompt = build_openclaw_prompt(instance)

        assert "\x00" not in prompt
        assert "\\x00\\x00" in prompt
        assert prompt.endswith("\\x00\\x00\n</pr_description>")

    def test_normal_prompt_template_is_unchanged_without_nul(self) -> None:
        instance = _make_instance()
        prompt = build_openclaw_prompt(instance)

        assert prompt.startswith("Solve the following issue.\n\n<pr_description>")
        assert "Repository: django/django" in prompt
        assert "Issue ID: django__django-12345" in prompt
        assert "Base Commit: abc123" in prompt
        assert "Fix the bug in the ORM layer" in prompt
        assert prompt.endswith("</pr_description>")


class TestStructuredFieldNulRejection:
    @pytest.mark.parametrize("field", ["repo", "base_commit"])
    def test_nul_in_structured_field_raises_before_prompt_is_built(self, field: str) -> None:
        instance = _make_instance(**{field: "bad\x00value"})

        with pytest.raises(ValueError, match="must not contain NUL bytes"):
            build_openclaw_prompt(instance)

    def test_nul_in_repository_is_named_in_error(self) -> None:
        instance = _make_instance(repo="org/repo\x00")

        with pytest.raises(ValueError, match="repository"):
            build_openclaw_prompt(instance)

    def test_nul_in_base_commit_is_named_in_error(self) -> None:
        instance = _make_instance(base_commit="deadbeef\x00")

        with pytest.raises(ValueError, match="base commit"):
            build_openclaw_prompt(instance)

    def test_structured_nul_rejects_before_custom_prompt_loading(self) -> None:
        from unittest.mock import patch

        instance = _make_instance(repo="org\x00/repo")
        with patch("swe_runner.agents.openclaw.prompts.load_custom_prompt") as mock_load:
            with pytest.raises(ValueError, match="repository"):
                build_openclaw_prompt(instance, use_per_case_prompt=True)

        mock_load.assert_not_called()

    def test_nul_in_instance_id_is_rejected_before_prompt_resources(self) -> None:
        instance = _make_instance(instance_id="django__django-1\x002345")

        with pytest.raises(ValueError, match="Invalid instance_id"):
            build_openclaw_prompt(instance)


class TestPerCasePromptNulEscaping:
    def test_custom_prompt_file_with_nul_is_escaped(self, tmp_path: Path) -> None:
        prompts_dir = tmp_path / "prompts"
        prompts_dir.mkdir()
        (prompts_dir / "django__django-12345").write_text(
            "Read /testbed/module.py\x00then run pytest",
            encoding="utf-8",
        )

        prompt = build_openclaw_prompt(
            _make_instance(),
            use_per_case_prompt=True,
            prompts_dir=prompts_dir,
        )

        assert "\x00" not in prompt
        assert "Read /testbed/module.py\\x00then run pytest" in prompt
        assert "<task_guidance>" in prompt and "</task_guidance>" in prompt

    def test_custom_prompt_and_problem_statement_are_both_escaped(self, tmp_path: Path) -> None:
        prompts_dir = tmp_path / "prompts"
        prompts_dir.mkdir()
        (prompts_dir / "django__django-12345").write_text("guide\x00text", encoding="utf-8")

        prompt = build_openclaw_prompt(
            _make_instance(problem_statement="problem\x00text"),
            use_per_case_prompt=True,
            prompts_dir=prompts_dir,
        )

        assert "\x00" not in prompt
        assert "problem\\x00text" in prompt
        assert "guide\\x00text" in prompt
        assert prompt.index("</pr_description>") < prompt.index("<task_guidance>")

    def test_bom_and_multiple_nuls_in_custom_prompt_are_escaped(self, tmp_path: Path) -> None:
        prompts_dir = tmp_path / "prompts"
        prompts_dir.mkdir()
        (prompts_dir / "django__django-12345").write_bytes(
            b"\xef\xbb\xbfstart\x00middle\x00end"
        )

        prompt = build_openclaw_prompt(
            _make_instance(),
            use_per_case_prompt=True,
            prompts_dir=prompts_dir,
        )

        assert "\x00" not in prompt
        assert "start\\x00middle\\x00end" in prompt
        assert "\ufeff" not in prompt

    def test_custom_prompt_with_only_nul_is_escaped_not_dropped(self, tmp_path: Path) -> None:
        prompts_dir = tmp_path / "prompts"
        prompts_dir.mkdir()
        (prompts_dir / "django__django-12345").write_bytes(b"\x00")

        prompt = build_openclaw_prompt(
            _make_instance(),
            use_per_case_prompt=True,
            prompts_dir=prompts_dir,
        )

        assert "\x00" not in prompt
        assert "<task_guidance>" in prompt
        assert "\\x00" in prompt

    def test_nul_problem_with_missing_custom_prompt_still_escapes(self) -> None:
        prompt = build_openclaw_prompt(
            _make_instance(problem_statement="before\x00after"),
            use_per_case_prompt=True,
        )

        assert "\x00" not in prompt
        assert "before\\x00after" in prompt
        assert "<task_guidance>" not in prompt

    def test_custom_prompt_crlf_and_nul_are_preserved_and_escaped(self, tmp_path: Path) -> None:
        prompts_dir = tmp_path / "prompts"
        prompts_dir.mkdir()
        (prompts_dir / "django__django-12345").write_bytes(b"line1\r\nline2\x00end\r\n")

        prompt = build_openclaw_prompt(
            _make_instance(),
            use_per_case_prompt=True,
            prompts_dir=prompts_dir,
        )

        assert "\x00" not in prompt
        for fragment in ("line1\nline2", "line2\\x00end"):
            assert fragment in prompt
        assert prompt.endswith("line1\nline2\\x00end\n\n</task_guidance>")

    def test_missing_custom_prompt_still_skips_guidance(self) -> None:
        prompt = build_openclaw_prompt(
            _make_instance(),
            use_per_case_prompt=True,
        )

        assert "<task_guidance>" not in prompt
        assert "\x00" not in prompt


class TestAgentsTextNulEscaping:
    def test_skill_text_nul_is_escaped(self) -> None:
        agents_text = build_openclaw_agents_text(skill_text="# Skill\n\x00payload")

        assert "\x00" not in agents_text
        assert agents_text.endswith("# Skill\n\\x00payload")

    def test_normal_skill_text_is_appended_unchanged(self) -> None:
        agents_text = build_openclaw_agents_text(skill_text="# Skill\n\nDo X")

        assert agents_text.endswith("# Skill\n\nDo X")
        assert "\x00" not in agents_text

    def test_skill_text_with_only_nul_is_escaped(self) -> None:
        agents_text = build_openclaw_agents_text(skill_text="\x00")

        assert "\x00" not in agents_text
        assert agents_text.endswith("\\x00")

    def test_non_string_skill_text_is_rejected(self) -> None:
        with pytest.raises(TypeError, match="skill text"):
            build_openclaw_agents_text(skill_text=123)  # type: ignore[arg-type]
