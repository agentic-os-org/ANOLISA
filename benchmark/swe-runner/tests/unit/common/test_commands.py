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

"""Tests for shared command execution helpers."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.agents.lifecycle import AgentAdapter, PreparedAgentRun
from swe_runner.common.commands import run_command
from swe_runner.common.models import AgentConfig, AgentResult, OutputConfig, Settings, SWEInstance
from swe_runner.run.execution.instance_lifecycle import InstanceRunLifecycle
from swe_runner.run.workspace.docker import DockerManager


@pytest.mark.parametrize("args", ["echo hello", b"echo", bytearray(b"echo"), memoryview(b"echo")])
def test_run_command_rejects_scalar_arguments_before_launch(args: Any) -> None:
    with patch("swe_runner.common.commands.subprocess.run") as launch:
        with pytest.raises(TypeError, match="sequence of arguments"):
            run_command(args)
        launch.assert_not_called()


@pytest.mark.parametrize("args", [[], (), iter(())])
def test_run_command_rejects_empty_arguments_before_launch(args: Any) -> None:
    with patch("swe_runner.common.commands.subprocess.run") as launch:
        with pytest.raises(ValueError, match="must not be empty"):
            run_command(args)
        launch.assert_not_called()


def test_run_command_keeps_iterable_and_path_arguments(tmp_path: Path) -> None:
    args: Any = (arg for arg in ("echo", tmp_path))
    with patch("swe_runner.common.commands.subprocess.run") as launch:
        launch.return_value = MagicMock(stdout="", stderr="", returncode=0)
        result = run_command(args)
        assert result.args == ("echo", tmp_path)
        assert launch.call_args.args[0] == ["echo", tmp_path]


def test_run_command_normalizes_text_output() -> None:
    with patch("swe_runner.common.commands.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(stdout="out", stderr=None, returncode=0)

        result = run_command(["echo", "hello"], cwd=Path("/tmp/work"), timeout=5)

    assert result.args == ("echo", "hello")
    assert result.returncode == 0
    assert result.stdout == "out"
    assert result.stderr == ""
    assert result.output == "out"
    mock_run.assert_called_once_with(
        ["echo", "hello"],
        cwd="/tmp/work",
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
        encoding="utf-8",
        errors="replace",
    )


def test_run_command_forwards_env_copy_only_when_provided() -> None:
    caller_env = {"CUSTOM_FLAG": "1", "PATH": "/usr/bin"}
    with patch("swe_runner.common.commands.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(stdout="ok", stderr="", returncode=0)
        run_command(["echo", "hi"], env=caller_env)

    assert mock_run.call_args.kwargs["env"] == caller_env
    assert mock_run.call_args.kwargs["env"] is not caller_env

    with patch("swe_runner.common.commands.subprocess.run") as mock_raw:
        mock_raw.return_value = MagicMock(stdout=b"ok", stderr=b"", returncode=0)
        run_command(["echo", "hi"], env=caller_env, preserve_newlines=True)

    assert mock_raw.call_args.kwargs["env"] == caller_env
    assert mock_raw.call_args.kwargs["env"] is not caller_env

    with patch("swe_runner.common.commands.subprocess.run") as mock_default_raw:
        mock_default_raw.return_value = MagicMock(stdout=b"ok", stderr=b"", returncode=0)
        run_command(["echo", "hi"], preserve_newlines=True)

    assert "env" not in mock_default_raw.call_args.kwargs


def test_run_command_env_applies_to_child_process_without_mutating_os_environ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SWE_RUNNER_HOST_LEAK", "host-value")
    child_env = dict(os.environ)
    child_env.pop("SWE_RUNNER_HOST_LEAK", None)
    child_env["SWE_RUNNER_PINNED"] = "pinned-value"

    script = (
        "import json, os; "
        "print(json.dumps({'leak': os.environ.get('SWE_RUNNER_HOST_LEAK'), "
        "'pinned': os.environ.get('SWE_RUNNER_PINNED')}))"
    )
    result = run_command([sys.executable, "-c", script], env=child_env, check=True)
    assert json.loads(result.stdout) == {"leak": None, "pinned": "pinned-value"}
    assert os.environ.get("SWE_RUNNER_HOST_LEAK") == "host-value"
    assert "SWE_RUNNER_PINNED" not in os.environ


def test_run_command_preserves_subprocess_exceptions() -> None:
    with patch(
        "swe_runner.common.commands.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["sleep"], timeout=1),
    ):
        try:
            run_command(["sleep"], timeout=1)
        except subprocess.TimeoutExpired as exc:
            assert exc.timeout == 1
        else:
            raise AssertionError("Expected TimeoutExpired")


def _write_exit_script(tmp_path: Path, name: str, body: str) -> list[str]:
    script = tmp_path / name
    script.write_text(f"import sys\n{body}", encoding="utf-8")
    return [sys.executable, str(script)]


def test_run_command_check_true_preserves_stderr_diagnostics(tmp_path: Path) -> None:
    cmd = _write_exit_script(
        tmp_path,
        "fail_stderr.py",
        "sys.stdout.write('ignored stdout\\n')\nsys.stderr.write('daemon permission denied\\n')\nraise SystemExit(125)\n",
    )
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        run_command(cmd, check=True)

    exc = exc_info.value
    assert exc.returncode == 125
    assert exc.stderr == "daemon permission denied\n"
    assert exc.stdout == "ignored stdout\n"
    assert "125" in str(exc)
    assert "daemon permission denied" in str(exc)
    assert "ignored stdout" not in str(exc)


def test_run_command_check_true_falls_back_to_stdout_when_stderr_blank(tmp_path: Path) -> None:
    cmd = _write_exit_script(
        tmp_path,
        "fail_stdout.py",
        "sys.stderr.write('   \\n')\nsys.stdout.write('container name already in use\\n')\nraise SystemExit(1)\n",
    )
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        run_command(cmd, check=True)

    assert exc_info.value.returncode == 1
    assert "container name already in use" in str(exc_info.value)


def test_run_command_check_true_omits_trailing_colon_when_output_blank() -> None:
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        run_command([sys.executable, "-c", "raise SystemExit(2)"], check=True)

    message = str(exc_info.value)
    assert "exit status 2" in message
    assert not message.rstrip().endswith(":")


def test_run_command_check_true_preserve_newlines_decodes_error_streams(tmp_path: Path) -> None:
    cmd = _write_exit_script(
        tmp_path,
        "fail_binary.py",
        "sys.stdout.buffer.write(b'out line\\r\\n')\n"
        "sys.stderr.buffer.write(b'bad utf8 \\xff detail\\r\\n')\n"
        "raise SystemExit(3)\n",
    )
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        run_command(cmd, check=True, preserve_newlines=True, encoding="utf-8", errors="replace")

    exc = exc_info.value
    assert exc.returncode == 3
    assert exc.stdout == "out line\r\n"
    assert exc.stderr == "bad utf8 \ufffd detail\r\n"
    assert "bad utf8 \ufffd detail" in str(exc)


@pytest.mark.parametrize("returncode", [0, 1])
def test_preserve_stdout_bytes_keeps_diagnostics_readable(returncode: int) -> None:
    script = (
        "import sys\n"
        "sys.stdout.buffer.write(b'out \\xff\\r\\n')\n"
        "sys.stderr.buffer.write(b'err \\xff\\r\\n')\n"
        f"sys.exit({returncode})"
    )
    result = run_command([sys.executable, "-c", script], preserve_stdout_bytes=True)

    assert result.returncode == returncode
    assert result.stderr == "err \ufffd\r\n"
    if returncode == 0:
        assert result.stdout.encode("utf-8", "surrogateescape") == b"out \xff\r\n"
    else:
        assert result.stdout == "out \ufffd\r\n"


def test_run_command_check_true_returns_result_on_zero_exit() -> None:
    result = run_command([sys.executable, "-c", "print('ok')"], check=True)
    assert result.returncode == 0
    assert result.stdout.strip() == "ok"


def test_docker_start_failure_persists_stderr_diagnostics_in_instance_result(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    output_dir = tmp_path / "out"
    seen_commands: list[list[str]] = []

    class _DockerPrepareAdapter(AgentAdapter):
        @property
        def name(self) -> str:
            return "test-docker"

        def prepare(self, instance: SWEInstance, settings: Settings) -> PreparedAgentRun:
            del settings
            DockerManager("img:latest", instance_id=instance.instance_id, work_dir=work_dir).start()
            raise AssertionError("DockerManager.start() should have failed")

        def run(self, prepared: PreparedAgentRun) -> AgentResult:
            raise AssertionError("run() should not execute after failed prepare")

    def _fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_commands.append(list(args))
        if args[:2] == ["docker", "run"]:
            stderr = "docker: Error response from daemon: invalid mount config for type bind\n"
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(125, args, output="", stderr=stderr)
            return subprocess.CompletedProcess(args, 125, stdout="", stderr=stderr)
        return subprocess.CompletedProcess(args, 0, stdout="cid-1\n", stderr="")

    instance = SWEInstance(
        instance_id="repo__issue-99",
        repo="org/repo",
        base_commit="abc123",
        problem_statement="Fix bug",
        version="1.0",
        patch="",
        test_patch="",
    )
    settings = Settings(agent=AgentConfig(name="test-docker"), output=OutputConfig(output_dir=output_dir))

    with patch("swe_runner.common.commands.subprocess.run", side_effect=_fake_run):
        result = InstanceRunLifecycle(_DockerPrepareAdapter(), settings, output_dir).run(instance)

    assert result.success is False
    persisted = json.loads((output_dir / "results" / "repo__issue-99.json").read_text(encoding="utf-8"))
    assert persisted["success"] is False
    assert "125" in persisted["error"]
    assert "invalid mount config for type bind" in persisted["error"]
    assert not work_dir.exists()
    assert seen_commands[-1] == ["docker", "rm", "-f", "swe-repo__issue-99"]


def test_docker_cleanup_stop_failure_logs_stderr_diagnostics(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    manager = DockerManager("img:latest", instance_id="repo__issue-100", work_dir=work_dir)
    manager._container_id = "cid-100"
    seen_commands: list[list[str]] = []

    def _fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_commands.append(list(args))
        if args[:2] == ["docker", "stop"]:
            stderr = "Error response from daemon: cannot stop container: permission denied\n"
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, args, output="", stderr=stderr)
            return subprocess.CompletedProcess(args, 1, stdout="", stderr=stderr)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    with (
        caplog.at_level(logging.WARNING, logger="swe_runner.run.workspace.docker"),
        patch("swe_runner.common.commands.subprocess.run", side_effect=_fake_run),
    ):
        manager.cleanup(timeout=10)

    assert "DOCKER_STOP_FAILED" in caplog.text
    assert "cannot stop container: permission denied" in caplog.text
    assert seen_commands == [
        ["docker", "stop", "--time", "10", manager.container_name],
        ["docker", "rm", "-f", manager.container_name],
    ]
    assert not work_dir.exists()
