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

"""Prompt validation for the OpenClaw CLI client."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents.openclaw.client import OpenClawClient
from swe_runner.agents.openclaw.prompts import build_openclaw_prompt
from swe_runner.common.commands import CommandResult
from swe_runner.common.models import SWEInstance


def _client() -> OpenClawClient:
    return OpenClawClient(profile="profile-1", agent_id="swebench", cli_path="openclaw")


def _instance(**overrides: object) -> SWEInstance:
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


class TestPromptValidation:
    def test_nul_prompt_is_rejected_before_subprocess_launch(self) -> None:
        with patch("swe_runner.agents.openclaw.client.run_command") as mock_cmd:
            with pytest.raises(ValueError, match="prompt must not contain NUL bytes"):
                _client().run_prompt("fix\x00the bug", session_id="sess-1", timeout=30, max_steps=0)

        mock_cmd.assert_not_called()

    @pytest.mark.parametrize("bad_prompt", [None, 123, b"bytes", ["list"]])
    def test_non_string_prompt_is_rejected_before_subprocess_launch(self, bad_prompt: object) -> None:
        with patch("swe_runner.agents.openclaw.client.run_command") as mock_cmd:
            with pytest.raises(ValueError, match="prompt must be a string"):
                _client().run_prompt(bad_prompt, session_id="sess-1", timeout=30, max_steps=0)  # type: ignore[arg-type]

        mock_cmd.assert_not_called()

    def test_prompt_validation_precedes_session_and_timeout_validation(self) -> None:
        with patch("swe_runner.agents.openclaw.client.run_command") as mock_cmd:
            with pytest.raises(ValueError, match="prompt must not contain NUL bytes"):
                _client().run_prompt("bad\x00prompt", session_id="", timeout=-1, max_steps=0)

        mock_cmd.assert_not_called()

    def test_prompt_with_newlines_and_tabs_is_passed_unchanged(self) -> None:
        prompt = "line one\nline two\ttabbed"
        completed = CommandResult(args=(), returncode=0, stdout='{"ok":true}', stderr="")
        with patch(
            "swe_runner.agents.openclaw.client.run_command",
            return_value=completed,
        ) as mock_cmd:
            outcome = _client().run_prompt(prompt, session_id="sess-1", timeout=30, max_steps=0)

        assert outcome.returncode == 0
        assert outcome.error is None
        cmd = mock_cmd.call_args.args[0]
        for fragment in ("line one", "line two\ttabbed"):
            assert fragment in prompt
        assert cmd[cmd.index("--message") + 1] == prompt
        assert "\x00" not in prompt

    def test_unicode_prompt_without_nul_is_passed_unchanged(self) -> None:
        prompt = "修复 \u4ee3\u7801\u5e76\u8fd0\u884c\u6d4b\u8bd5 \U0001f680"
        completed = CommandResult(args=(), returncode=0, stdout="", stderr="")
        with patch(
            "swe_runner.agents.openclaw.client.run_command",
            return_value=completed,
        ) as mock_cmd:
            outcome = _client().run_prompt(prompt, session_id="sess-1", timeout=30, max_steps=0)

        assert outcome.returncode == 0
        cmd = mock_cmd.call_args.args[0]
        assert cmd[cmd.index("--message") + 1] == prompt

    def test_empty_prompt_remains_allowed_by_client_validation(self) -> None:
        completed = CommandResult(args=(), returncode=0, stdout="", stderr="")
        with patch(
            "swe_runner.agents.openclaw.client.run_command",
            return_value=completed,
        ) as mock_cmd:
            outcome = _client().run_prompt("", session_id="sess-1", timeout=30, max_steps=0)

        assert outcome.returncode == 0
        cmd = mock_cmd.call_args.args[0]
        assert cmd[cmd.index("--message") + 1] == ""


class TestBuiltPromptIntegration:
    def test_built_prompt_with_nul_problem_is_launchable(self) -> None:
        instance = _instance(problem_statement="problem\x00statement")
        prompt = build_openclaw_prompt(instance)
        completed = CommandResult(args=(), returncode=0, stdout="", stderr="")

        with patch(
            "swe_runner.agents.openclaw.client.run_command",
            return_value=completed,
        ) as mock_cmd:
            outcome = _client().run_prompt(prompt, session_id="sess-1", timeout=30, max_steps=0)

        assert outcome.returncode == 0
        cmd = mock_cmd.call_args.args[0]
        message = cmd[cmd.index("--message") + 1]
        assert "\x00" not in message
        assert "problem\\x00statement" in message

    def test_built_prompt_with_nul_custom_guidance_is_launchable(self, tmp_path: Path) -> None:
        prompts_dir = tmp_path / "prompts"
        prompts_dir.mkdir()
        (prompts_dir / "django__django-12345").write_text("guide\x00line", encoding="utf-8")
        prompt = build_openclaw_prompt(
            _instance(),
            use_per_case_prompt=True,
            prompts_dir=prompts_dir,
        )
        completed = CommandResult(args=(), returncode=0, stdout="", stderr="")

        with patch(
            "swe_runner.agents.openclaw.client.run_command",
            return_value=completed,
        ) as mock_cmd:
            outcome = _client().run_prompt(prompt, session_id="sess-1", timeout=30, max_steps=0)

        assert outcome.returncode == 0
        message = mock_cmd.call_args.args[0][mock_cmd.call_args.args[0].index("--message") + 1]
        assert "\x00" not in message
        assert "guide\\x00line" in message

    def test_nul_problem_with_per_case_disabled_is_launchable(self) -> None:
        instance = _instance(problem_statement="before\x00after")
        prompt = build_openclaw_prompt(instance, use_per_case_prompt=False)
        completed = CommandResult(args=(), returncode=0, stdout="", stderr="")

        with patch(
            "swe_runner.agents.openclaw.client.run_command",
            return_value=completed,
        ) as mock_cmd:
            outcome = _client().run_prompt(prompt, session_id="sess-1", timeout=30, max_steps=0)

        assert outcome.returncode == 0
        message = mock_cmd.call_args.args[0][mock_cmd.call_args.args[0].index("--message") + 1]
        assert "\x00" not in message
        assert "before\\x00after" in message

    def test_repository_nul_fails_before_client_is_constructed(self) -> None:
        instance = _instance(repo="org\x00/repo")
        with patch("swe_runner.agents.openclaw.client.run_command") as mock_cmd:
            with pytest.raises(ValueError, match="repository"):
                build_openclaw_prompt(instance)

        mock_cmd.assert_not_called()
