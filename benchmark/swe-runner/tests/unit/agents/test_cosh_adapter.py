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

"""Unit tests for CoshAdapter adapter."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.agents import AgentNotFoundError, AgentStepLimitError, AgentTimeoutError, get_agent
from swe_runner.agents.cosh.adapter import STEP_LIMIT_EXIT_CODE, CoshAdapter
from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.common.commands import CommandResult
from swe_runner.common.models import AgentConfig, AgentResult, Settings, SWEInstance
from swe_runner.run.execution.instance_lifecycle import InstanceRunLifecycle


@pytest.fixture
def agent() -> CoshAdapter:
    return CoshAdapter()


def make_prepared(*, max_turns: int = 0) -> PreparedAgentRun:
    instance = SWEInstance(
        instance_id="test-instance",
        repo="example/repo",
        version="1",
        base_commit="abc123",
        problem_statement="Fix it",
        patch="",
        test_patch="",
    )
    settings = Settings(agent=AgentConfig(name="cosh", timeout=1800, step_limit=max_turns))
    return PreparedAgentRun(
        instance=instance,
        settings=settings,
        work_dir=Path("/tmp/workdir"),
        prompt="fix the bug",
        timeout=1800,
        max_turns=max_turns,
    )


# -- Basic property test --


def test_cosh_adapter_name(agent: CoshAdapter) -> None:
    assert agent.name == "cosh"


# -- Success case --


@patch("swe_runner.agents.cosh.adapter.run_command")
def test_cosh_adapter_run_success(mock_run: MagicMock, agent: CoshAdapter) -> None:
    mock_run.return_value = CommandResult(
        args=("cosh",),
        returncode=0,
        stdout="done output\n",
        stderr="",
    )

    result = agent.run(make_prepared())

    assert isinstance(result, AgentResult)
    assert result.success is True
    assert result.error is None
    assert "done output" in result.raw_output
    assert result.patch is None
    assert result.duration_seconds >= 0

    mock_run.assert_called_once()
    call_args = mock_run.call_args
    assert call_args.kwargs["cwd"] == Path("/tmp/workdir")


# -- max_turns flag --


@patch("swe_runner.agents.cosh.adapter.run_command")
def test_cosh_adapter_run_with_max_turns(mock_run: MagicMock, agent: CoshAdapter) -> None:
    mock_run.return_value = CommandResult(args=("cosh",), stdout="", stderr="", returncode=0)

    agent.run(make_prepared(max_turns=10))

    call_args = mock_run.call_args
    cmd = call_args.args[0]
    assert "--max-session-turns" in cmd
    assert "10" in cmd


@patch("swe_runner.agents.cosh.adapter.run_command")
def test_cosh_adapter_run_without_max_turns(mock_run: MagicMock, agent: CoshAdapter) -> None:
    mock_run.return_value = CommandResult(args=("cosh",), stdout="", stderr="", returncode=0)

    agent.run(make_prepared())

    call_args = mock_run.call_args
    cmd = call_args.args[0]
    assert "--max-session-turns" not in cmd


# -- Timeout --


@patch("swe_runner.agents.cosh.adapter.run_command", side_effect=subprocess.TimeoutExpired(cmd="cosh", timeout=1800))
def test_cosh_adapter_timeout(mock_run: MagicMock, agent: CoshAdapter) -> None:
    with pytest.raises(AgentTimeoutError, match="timed out"):
        agent.run(make_prepared())


# -- Binary not found --


@patch("swe_runner.agents.cosh.adapter.run_command", side_effect=FileNotFoundError("cosh not found"))
def test_cosh_adapter_not_found(mock_run: MagicMock, agent: CoshAdapter) -> None:
    with pytest.raises(AgentNotFoundError, match="not found"):
        agent.run(make_prepared())


# -- Step limit --


@patch("swe_runner.agents.cosh.adapter.run_command")
def test_cosh_adapter_step_limit(mock_run: MagicMock, agent: CoshAdapter) -> None:
    mock_run.return_value = CommandResult(args=("cosh",), stdout="", stderr="", returncode=STEP_LIMIT_EXIT_CODE)

    with pytest.raises(AgentStepLimitError, match="step limit"):
        agent.run(make_prepared())


@patch("swe_runner.agents.cosh.adapter.run_command")
def test_cosh_adapter_zero_exit_with_stderr_warnings_keeps_error_none(
    mock_run: MagicMock, agent: CoshAdapter
) -> None:
    mock_run.return_value = CommandResult(
        args=("cosh",),
        stdout="done\n",
        stderr="warning: deprecated option\n",
        returncode=0,
    )

    result = agent.run(make_prepared())

    assert result.success is True
    assert result.error is None


# -- Non-zero exit code --


@patch("swe_runner.agents.cosh.adapter.run_command")
def test_cosh_adapter_nonzero_exit(mock_run: MagicMock, agent: CoshAdapter) -> None:
    mock_run.return_value = CommandResult(args=("cosh",), stdout="some output", stderr="error msg", returncode=1)

    result = agent.run(make_prepared())

    assert isinstance(result, AgentResult)
    assert result.success is False
    assert result.error == "cosh exited with return code 1: error msg"
    assert "some output" in result.raw_output
    assert "error msg" in result.raw_output


@pytest.mark.parametrize(
    ("stdout", "stderr", "returncode", "expected_error"),
    [
        ("Error: auth failed\n", "   \n", 2, "cosh exited with return code 2: Error: auth failed"),
        ("", "", 137, "cosh exited with return code 137"),
        (" \t\n ", "\n", -9, "cosh exited with return code -9"),
    ],
)
@patch("swe_runner.agents.cosh.adapter.run_command")
def test_cosh_adapter_nonzero_exit_error_fallbacks(
    mock_run: MagicMock,
    agent: CoshAdapter,
    stdout: str,
    stderr: str,
    returncode: int,
    expected_error: str,
) -> None:
    mock_run.return_value = CommandResult(args=("cosh",), stdout=stdout, stderr=stderr, returncode=returncode)

    result = agent.run(make_prepared())

    assert result.success is False
    assert result.error == expected_error


def test_cosh_adapter_nonzero_exit_error_persists_in_result_summary(tmp_path: Path) -> None:
    prepared = make_prepared()
    output_dir = tmp_path / "run-out"
    adapter = CoshAdapter()

    with (
        patch.object(adapter, "prepare", return_value=prepared),
        patch(
            "swe_runner.agents.cosh.adapter.run_command",
            return_value=CommandResult(
                args=("cosh",),
                stdout="working...\n",
                stderr="Error: invalid API key\n",
                returncode=1,
            ),
        ),
        patch("swe_runner.run.execution.finalization.patches.extract_patch", return_value=None),
    ):
        outcome = InstanceRunLifecycle(adapter, prepared.settings, output_dir).run(prepared.instance)

    assert outcome.success is False
    assert outcome.agent_result.error == "cosh exited with return code 1: Error: invalid API key"
    saved = json.loads((output_dir / "results" / f"{prepared.instance.instance_id}.json").read_text(encoding="utf-8"))
    assert saved["success"] is False
    assert saved["error"] == "cosh exited with return code 1: Error: invalid API key"


# -- Registry --


def test_cosh_adapter_registered() -> None:
    agent_instance = get_agent("cosh")
    assert isinstance(agent_instance, CoshAdapter)


# -- Path and pre-Docker resource validation --


def test_cosh_adapter_path_validation_and_pre_docker_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad_path in ("", "   ", "cosh\x00", "cosh\n", "cosh\x7f", "cosh\x85"):
        with pytest.raises(ValueError, match="cosh_path"):
            CoshAdapter(cosh_path=bad_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)
    assert CoshAdapter(cosh_path="~/bin/cosh")._cosh_path == str(home / "bin" / "cosh")
    assert CoshAdapter(cosh_path="./~/bin/cosh")._cosh_path == str(tmp_path / "~" / "bin" / "cosh")
    assert CoshAdapter(cosh_path="./cosh")._cosh_path == "./cosh"
    assert CoshAdapter(cosh_path=" my cosh ")._cosh_path == " my cosh "
    for key in ("HOME", "USERPROFILE", "HOMEPATH"):
        monkeypatch.setenv(key, "   ")
    with pytest.raises(ValueError, match="home directory"):
        CoshAdapter(cosh_path="~/bin/cosh")
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    inst = make_prepared().instance
    for bad_inst, bad_cfg in (
        (inst.model_copy(update={"instance_id": "../escape"}), AgentConfig(name="cosh", per_case_prompt=True)),
        (inst.model_copy(update={"instance_id": "bad\x85id"}), AgentConfig(name="cosh", per_case_prompt=True)),
        (inst, AgentConfig(name="cosh", use_skill=True, skills_dir=blocker)),
        (inst, AgentConfig(name="cosh", per_case_prompt=True, prompts_dir=blocker / "sub")),
    ):
        with patch("swe_runner.agents.cosh.adapter.DockerManager") as mock_dm:
            with pytest.raises(ValueError):
                CoshAdapter().prepare(bad_inst, Settings(agent=bad_cfg))
            mock_dm.assert_not_called()


def test_cosh_adapter_prepare_validates_instance_id_with_default_guidance_flags() -> None:
    inst = make_prepared().instance
    settings = Settings(agent=AgentConfig(name="cosh"))
    assert settings.agent.use_skill is False
    assert settings.agent.per_case_prompt is False
    for bad_id in ("", "   ", " id ", "bad\x00id", "bad\nid", "bad\x7fid", "bad\x85id", "../escape"):
        bad_inst = inst.model_copy(update={"instance_id": bad_id})
        with patch("swe_runner.agents.cosh.adapter.DockerManager") as mock_dm:
            with pytest.raises(ValueError, match="Invalid instance_id"):
                CoshAdapter().prepare(bad_inst, settings)
            mock_dm.assert_not_called()
            mock_dm.return_value.start.assert_not_called()
    with patch("swe_runner.agents.cosh.adapter.DockerManager.start") as mock_start:
        with pytest.raises(ValueError, match="Invalid instance_id"):
            CoshAdapter().prepare(inst.model_copy(update={"instance_id": "bad\x85id"}), settings)
        mock_start.assert_not_called()


# -- Launch error classification --


@patch("swe_runner.agents.cosh.adapter.run_command", side_effect=NotADirectoryError(20, "Not a directory", None))
@patch("os.path.isdir", return_value=False)
@patch("os.path.isfile", return_value=True)
def test_cosh_adapter_not_directory_error_reports_missing_work_dir(
    mock_isfile: MagicMock, mock_isdir: MagicMock, mock_run: MagicMock, agent: CoshAdapter
) -> None:
    for prepared in (make_prepared(), make_prepared(max_turns=10)):
        with pytest.raises(FileNotFoundError) as caught:
            agent.run(prepared)
        assert str(caught.value) == f"Agent working directory does not exist: {prepared.work_dir}"
    assert mock_run.call_count == 2 and mock_isfile.called and mock_isdir.called


@patch("swe_runner.agents.cosh.adapter.run_command", side_effect=FileNotFoundError(2, "No such file", "/missing/cosh"))
@patch("pathlib.Path.is_file", side_effect=PermissionError(13, "Permission denied"))
@patch("shutil.which", return_value=None)
def test_cosh_adapter_missing_binary_does_not_call_path_is_file(
    mock_which: MagicMock, mock_is_file: MagicMock, mock_run: MagicMock, agent: CoshAdapter
) -> None:
    for cosh_path in ("cosh", "/missing/cosh"):
        with pytest.raises(AgentNotFoundError, match="not found in PATH"):
            CoshAdapter(cosh_path=cosh_path).run(make_prepared())
    assert mock_run.call_count == 2 and mock_which.called
    mock_is_file.assert_not_called()
