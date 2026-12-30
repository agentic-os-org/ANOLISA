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

"""Cosh prompt argv sanitization and command construction."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.agents.cosh import adapter as cosh_adapter
from swe_runner.agents.cosh.adapter import CoshAdapter
from swe_runner.common.commands import CommandResult
from swe_runner.agents import PreparedAgentRun
from swe_runner.common.models import AgentConfig, AgentResult, Settings, SWEInstance


def _instance() -> SWEInstance:
    return SWEInstance(
        instance_id="fixture-cosh-prompt",
        repo="example/repo",
        version="1",
        base_commit="fixture-revision",
        problem_statement="Fixture task",
        patch="",
        test_patch="",
    )


def _prepared(tmp_path: Path, prompt: object, *, max_turns: int = 0) -> PreparedAgentRun:
    return PreparedAgentRun(
        instance=_instance(),
        settings=Settings(),
        work_dir=tmp_path,
        prompt=prompt,  # type: ignore[arg-type]
        timeout=60,
        max_turns=max_turns,
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("plain prompt", "plain prompt"),
        ("line1\nline2\tindented", "line1\nline2\tindented"),
        ("unicode \U0001f680 text", "unicode \U0001f680 text"),
        ("nul\x00inside", "nul\\x00inside"),
        ("\x00\x00", "\\x00\\x00"),
        ("\ud800", "\\ud800"),
        ("\udfff", "\\udfff"),
        ("a\ud800b\x00c", "a\\ud800b\\x00c"),
    ],
)
def test_escape_prompt_for_argv_preserves_text_and_escapes_unsafe_values(raw: str, expected: str) -> None:
    result = cosh_adapter._escape_prompt_for_argv(raw)
    assert result == expected
    assert "\x00" not in result
    for char in result:
        assert not 0xD800 <= ord(char) <= 0xDFFF


@pytest.mark.parametrize("raw", [None, 123, b"bytes", ["list"], {"dict": 1}])
def test_escape_prompt_for_argv_rejects_non_strings(raw: object) -> None:
    with pytest.raises(ValueError, match="must be a string"):
        cosh_adapter._escape_prompt_for_argv(raw)


@pytest.mark.parametrize("max_turns", [0, -1])
def test_build_command_omits_turn_flag_without_positive_limit(max_turns: int) -> None:
    command = cosh_adapter._build_cosh_command("cosh", max_turns, "fix it")
    assert command == ["cosh", "--yolo", "fix it"]
    assert "--max-session-turns" not in command
    for part in command:
        assert "\x00" not in part


@pytest.mark.parametrize("max_turns", [1, 7, 100])
def test_build_command_places_turn_limit_before_prompt(max_turns: int) -> None:
    command = cosh_adapter._build_cosh_command("/bin/cosh", max_turns, "fix it")
    assert command == ["/bin/cosh", "--yolo", "--max-session-turns", str(max_turns), "fix it"]
    assert command.index("--max-session-turns") < command.index("fix it")
    for part in command:
        assert part


@patch("swe_runner.agents.cosh.adapter.run_command")
def test_run_escapes_prompt_before_launch(mock_run: MagicMock, tmp_path: Path) -> None:
    mock_run.return_value = CommandResult(args=("cosh",), returncode=0, stdout="ok", stderr="")
    for prompt in ("a\x00b", "\ud800", "x\x00\udfffy"):
        result = CoshAdapter().run(_prepared(tmp_path, prompt, max_turns=3))
        assert isinstance(result, AgentResult)
        assert result.success is True
        command = mock_run.call_args.args[0]
        assert command[-1] != prompt or "\x00" not in prompt
        for part in command:
            assert "\x00" not in part
            for char in part:
                assert not 0xD800 <= ord(char) <= 0xDFFF
    assert mock_run.call_count == 3


@patch("swe_runner.agents.cosh.adapter.DockerManager")
@patch("swe_runner.agents.cosh.adapter.get_git_revision", return_value="rev")
@patch("swe_runner.agents.cosh.adapter.build_prompt")
def test_prepare_escapes_prompt_for_argv(
    mock_prompt: MagicMock, _revision: MagicMock, mock_docker: MagicMock, tmp_path: Path
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    docker = MagicMock()
    docker.start.return_value = work_dir
    docker.container_name = "fixture-container"
    mock_docker.return_value = docker
    mock_prompt.return_value = "bad\x00prompt\ud800"
    settings = Settings(agent=AgentConfig(name="cosh", timeout=123, step_limit=7))
    prepared = CoshAdapter().prepare(_instance(), settings)
    assert prepared.prompt == "bad\\x00prompt\\ud800"
    assert "\x00" not in prepared.prompt
    for char in prepared.prompt:
        assert not 0xD800 <= ord(char) <= 0xDFFF
    assert prepared.max_turns == 7



def test_log_safe_text_escapes_control_characters() -> None:
    raw = "a\nb\rc\td\\e\x1bf"
    escaped = cosh_adapter._log_safe_text(raw)
    assert escaped == "a\\nb\\rc\\td\\\\e\\x1bf"
    for forbidden in ("\n", "\r", "\t", "\x1b"):
        if forbidden in raw:
            assert forbidden not in escaped


@patch("swe_runner.agents.cosh.adapter.run_command")
def test_debug_log_sanitizes_prompt_newlines(mock_run: MagicMock, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    mock_run.return_value = CommandResult(args=("cosh",), returncode=0, stdout="", stderr="")
    with caplog.at_level(logging.DEBUG, logger="swe_runner.agents.cosh.adapter"):
        CoshAdapter().run(_prepared(tmp_path, "line1\nline2\x00end"))
    messages = [record.getMessage() for record in caplog.records]
    assert any("COSH_AGENT_COMMAND" in message for message in messages)
    for message in messages:
        if "COSH_AGENT_COMMAND" in message:
            assert "\n" not in message
            assert "line1" in message


def test_directory_path_syntax_detection() -> None:
    for raw in ("~", ".", "..", "cosh/", "dir/cosh/.", "dir/cosh/.."):
        assert cosh_adapter._has_directory_path_syntax(raw) is True
    for raw in ("cosh", "./cosh", "/opt/bin/cosh", "my cosh"):
        assert cosh_adapter._has_directory_path_syntax(raw) is False


def test_adapter_rejects_directory_path_syntax() -> None:
    for raw in ("~", ".", "..", "cosh/", "dir/cosh/."):
        with pytest.raises(ValueError, match="directory path"):
            CoshAdapter(cosh_path=raw)
