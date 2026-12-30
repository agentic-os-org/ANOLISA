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

"""Regression tests for OpenClaw sandbox CLI nonzero-exit diagnostics."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents import AgentAdapter, PreparedAgentRun
from swe_runner.agents.openclaw.sandbox import OpenClawSandboxManager, OpenClawSandboxSpec
from swe_runner.common.models import AgentResult, Settings, SWEInstance
from swe_runner.run.execution.instance_lifecycle import InstanceRunLifecycle


def _spec(tmp_path: Path, *, agent_id: str = "django__django-13448") -> OpenClawSandboxSpec:
    workspace = tmp_path / "workspace"
    testbed_dir = workspace / "repo"
    testbed_dir.mkdir(parents=True)
    return OpenClawSandboxSpec(
        agent_id=agent_id,
        image_name="swebench/django-13448:latest",
        workspace_root=workspace / "openclaw-workspace",
        testbed_dir=testbed_dir,
    )


@pytest.mark.parametrize(
    ("returncode", "stderr", "stdout", "expected_message"),
    [
        (
            1,
            "  docker daemon permission denied\n",
            "ignored stdout",
            "OpenClaw sandbox recreate failed for case-1 (exit code 1): docker daemon permission denied",
        ),
        (
            2,
            "   \n",
            "  profile config missing\n",
            "OpenClaw sandbox recreate failed for case-1 (exit code 2): profile config missing",
        ),
        (
            137,
            "",
            "   ",
            "OpenClaw sandbox recreate failed for case-1 (exit code 137)",
        ),
    ],
)
def test_remove_agent_containers_surfaces_nonzero_diagnostics_and_reaps_stale_containers(
    tmp_path: Path,
    returncode: int,
    stderr: str,
    stdout: str,
    expected_message: str,
) -> None:
    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1", cli_path="openclaw")
    commands: list[list[str]] = []

    def fake_subprocess_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(cmd)
        if cmd[0] == "openclaw":
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(returncode, cmd, output=stdout, stderr=stderr)
            return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="cid-stale\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        patch("swe_runner.common.commands.subprocess.run", side_effect=fake_subprocess_run),
        pytest.raises(RuntimeError) as exc_info,
    ):
        manager.remove_agent_containers("case-1")

    assert str(exc_info.value) == expected_message
    assert ["docker", "rm", "-f", "cid-stale"] in commands


@pytest.mark.parametrize(
    ("returncode", "stderr", "stdout", "expected_message"),
    [
        (
            1,
            "  unknown config key plugins.entries.headroom\n",
            "not json",
            "OpenClaw sandbox explain failed for django__django-13448 (exit code 1): unknown config key plugins.entries.headroom",
        ),
        (
            2,
            "",
            "  invalid profile path\n",
            "OpenClaw sandbox explain failed for django__django-13448 (exit code 2): invalid profile path",
        ),
        (
            3,
            "",
            "",
            "OpenClaw sandbox explain failed for django__django-13448 (exit code 3)",
        ),
    ],
)
def test_check_agent_config_surfaces_nonzero_diagnostics(
    tmp_path: Path,
    returncode: int,
    stderr: str,
    stdout: str,
    expected_message: str,
) -> None:
    spec = _spec(tmp_path)
    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1", cli_path="openclaw")

    def fake_subprocess_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if kwargs.get("check"):
            raise subprocess.CalledProcessError(returncode, cmd, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)

    with (
        patch("swe_runner.common.commands.subprocess.run", side_effect=fake_subprocess_run),
        pytest.raises(RuntimeError) as exc_info,
    ):
        manager._check_agent_config(spec)

    assert str(exc_info.value) == expected_message


def test_sandbox_explain_nonzero_exit_persists_stderr_through_instance_lifecycle(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text('{"agents":{"list":[{"id":"main","default":true}]}}', encoding="utf-8")
    spec = _spec(tmp_path)
    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1", cli_path="openclaw")

    class _SandboxPrepareAdapter(AgentAdapter):
        @property
        def name(self) -> str:
            return "openclaw"

        def prepare(self, instance: SWEInstance, settings: Settings) -> PreparedAgentRun:
            del instance, settings
            manager.configure(spec)
            raise AssertionError("configure should have failed")

        def run(self, prepared: PreparedAgentRun) -> AgentResult:
            del prepared
            raise AssertionError("run should not be called when prepare fails")

    def fake_subprocess_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[:5] == ["openclaw", "--profile", "prof-1", "sandbox", "explain"]:
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, cmd, output="", stderr="docker socket unavailable\n")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="docker socket unavailable\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    instance = SWEInstance(
        instance_id="django__django-13448",
        repo="django/django",
        version="4.0",
        base_commit="abc123",
        problem_statement="Fix issue",
        patch="",
        test_patch="",
    )
    output_dir = tmp_path / "out"

    with patch("swe_runner.common.commands.subprocess.run", side_effect=fake_subprocess_run):
        result = InstanceRunLifecycle(_SandboxPrepareAdapter(), Settings(), output_dir).run(instance)

    assert result.success is False
    saved = json.loads((output_dir / "results" / "django__django-13448.json").read_text(encoding="utf-8"))
    assert saved["error"] == (
        "Prepare error: OpenClaw sandbox explain failed for django__django-13448 "
        "(exit code 1): docker socket unavailable"
    )
