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

"""Offline regression tests for OpenClaw sandbox CLI resilience and explain parsing."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents import AgentAdapter, PreparedAgentRun
from swe_runner.agents.openclaw import sandbox as sandbox_mod
from swe_runner.agents.openclaw.sandbox import OpenClawSandboxManager, OpenClawSandboxSpec
from swe_runner.common.commands import CommandResult
from swe_runner.common.models import AgentResult, Settings, SWEInstance
from swe_runner.run.execution.instance_lifecycle import InstanceRunLifecycle


def _spec(tmp_path: Path, *, agent_id: str = "django__django-13448") -> OpenClawSandboxSpec:
    workspace = tmp_path / "workspace"
    testbed_dir = workspace / "repo"
    testbed_dir.mkdir(parents=True, exist_ok=True)
    return OpenClawSandboxSpec(
        agent_id=agent_id,
        image_name="swebench/django-13448:latest",
        workspace_root=workspace / "openclaw-workspace",
        testbed_dir=testbed_dir,
    )


def _completed(cmd: list[str], stdout: str = "", stderr: str = "", returncode: int = 0) -> CommandResult:
    return CommandResult(args=tuple(cmd), returncode=returncode, stdout=stdout, stderr=stderr)


def _setup_host_tokenless(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    extensions = tmp_path / "host-extensions"
    ext_dir = extensions / "tokenless"
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "openclaw.plugin.json").write_text('{"id": "tokenless"}', encoding="utf-8")

    bin_dir = tmp_path / "host-tokenless-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    binary = bin_dir / "tokenless"
    binary.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    binary.chmod(0o755)

    monkeypatch.setattr(sandbox_mod, "resolve_openclaw_state_dir_from_env", lambda: None)
    monkeypatch.setattr(sandbox_mod, "_HOST_OPENCLAW_EXTENSIONS_DIR", extensions)
    monkeypatch.setattr(sandbox_mod, "_HOST_TOKENLESS_BIN_DIR", bin_dir)
    monkeypatch.setattr(sandbox_mod, "_HOST_TOKENLESS_EXTRA_BIN_DIRS", ())
    monkeypatch.setattr(shutil, "which", lambda _name: None)


@pytest.mark.parametrize(
    "stdout_builder",
    [
        lambda ws: "[tokenless] OpenClaw plugin registered\n" + json.dumps({"sandbox": {"workspaceRoot": ws}}) + "\n",
        lambda ws: "\ufeff" + json.dumps({"sandbox": {"workspaceRoot": ws}}),
        lambda ws: (
            "\ufeff[tokenless] OpenClaw plugin registered\n"
            "[tokenless] options={\"verbose\": true}\n"
            "Warning: experimental sandbox flag {alpha}\n"
            + json.dumps({"sandbox": {"mode": "all", "backend": "docker", "workspaceRoot": ws}}, indent=2)
            + "\n[tokenless] explain finished\n"
        ),
        lambda ws: (
            "[tokenless] plugin init\r\n"
            "  " + json.dumps({"sandbox": {"workspaceRoot": ws}}) + "  \r\n"
            "[tokenless] done\r\n"
        ),
    ],
)
def test_check_agent_config_accepts_tokenless_verbose_prefix_bom_and_trailing_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stdout_builder: object,
) -> None:
    _setup_host_tokenless(tmp_path, monkeypatch)
    config_path = tmp_path / "profile" / "openclaw.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text('{"agents": {"list": [{"id": "main", "default": true}]}}', encoding="utf-8")
    spec = _spec(tmp_path)
    explain_stdout = stdout_builder(str(spec.workspace_root))  # type: ignore[operator]

    def fake_run(cmd: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        if "explain" in cmd:
            return _completed(cmd, stdout=explain_stdout)
        return _completed(cmd)

    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1", cli_path="openclaw", tokenless=True)
    with patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run):
        manager.configure(spec)

    written = json.loads(config_path.read_text(encoding="utf-8"))
    assert written["plugins"]["entries"]["tokenless"]["config"]["verbose"] is True


def test_check_agent_config_rejects_malformed_empty_non_dict_and_multi_object_stdout(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1", cli_path="openclaw")
    valid_obj = json.dumps({"sandbox": {"workspaceRoot": str(spec.workspace_root)}})

    # First verify log-prefixed single JSON object succeeds under the resilient extractor.
    with patch(
        "swe_runner.agents.openclaw.sandbox.run_command",
        return_value=_completed(["openclaw"], stdout=f"[tokenless] OpenClaw plugin registered\n{valid_obj}\n"),
    ):
        manager._check_agent_config(spec)

    invalid_payloads = [
        "",
        "   \n\t\r\n",
        "\ufeff   \n",
        "[tokenless] OpenClaw plugin registered\n",
        "[tokenless] OpenClaw plugin registered\n[1, 2, 3]\n",
        f"[{valid_obj}]",
        '"just a string"',
        "42",
        "null",
        f'{{"outer": {valid_obj}, "broken": [',
        f"{valid_obj} trailing garbage",
        f"{valid_obj}\n{valid_obj}\n",
        f'{{"log": "first"}}\n{valid_obj}\n',
        f'{valid_obj} {{"extra": 1}}',
        f'{{"sandbox": {{"workspaceRoot": {json.dumps(str(spec.workspace_root))}}}, "huge": {"9" * 5000}}}',
    ]
    for bad_stdout in invalid_payloads:
        with (
            patch(
                "swe_runner.agents.openclaw.sandbox.run_command",
                return_value=_completed(["openclaw"], stdout=bad_stdout),
            ),
            pytest.raises(RuntimeError, match="returned invalid JSON"),
        ):
            manager._check_agent_config(spec)


@pytest.mark.parametrize(
    ("sandbox_payload", "expected_match"),
    [
        ({"mode": "off"}, "sandbox.mode"),
        ({"mode": "OFF"}, "sandbox.mode"),
        ({"mode": " off "}, "sandbox.mode"),
        ({"mode": "none"}, "sandbox.mode"),
        ({"mode": "NONE"}, "sandbox.mode"),
        ({"mode": False}, "sandbox.mode"),
        ({"mode": ""}, "sandbox.mode"),
        ({"mode": "   "}, "sandbox.mode"),
        ({"mode": None}, "sandbox.mode"),
        ({"mode": 0}, "sandbox.mode"),
        ({"backend": "local"}, "sandbox.backend"),
        ({"backend": "host"}, "sandbox.backend"),
        ({"backend": "podman"}, "sandbox.backend"),
        ({"backend": "ssh"}, "sandbox.backend"),
        ({"backend": ""}, "sandbox.backend"),
        ({"backend": None}, "sandbox.backend"),
        ({"backend": False}, "sandbox.backend"),
        ({"backend": 123}, "sandbox.backend"),
        ({"mode": "all", "backend": "local"}, "sandbox.backend"),
        ({"mode": "off", "backend": "docker"}, "sandbox.mode"),
    ],
)
def test_check_agent_config_rejects_explicit_disabled_mode_and_non_docker_backend(
    tmp_path: Path,
    sandbox_payload: dict[str, object],
    expected_match: str,
) -> None:
    spec = _spec(tmp_path)
    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1", cli_path="openclaw")
    payload = {"sandbox": {**sandbox_payload, "workspaceRoot": str(spec.workspace_root)}}

    with (
        patch(
            "swe_runner.agents.openclaw.sandbox.run_command",
            return_value=_completed(["openclaw"], stdout=json.dumps(payload)),
        ),
        pytest.raises(RuntimeError, match=expected_match) as exc_info,
    ):
        manager._check_agent_config(spec)
    assert spec.agent_id in str(exc_info.value)


def test_check_agent_config_accepts_valid_explicit_and_minimal_sandbox_fields(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1", cli_path="openclaw")

    valid_payloads = [
        {"sandbox": {"workspaceRoot": str(spec.workspace_root)}},
        {"sandbox": {"mode": "all", "backend": "docker", "workspaceRoot": str(spec.workspace_root)}},
        {"sandbox": {"mode": "non-main", "backend": "docker", "workspaceRoot": str(spec.workspace_root)}},
    ]
    for payload in valid_payloads:
        stdout = f"[tokenless] OpenClaw plugin registered\n{json.dumps(payload)}\n"
        with patch(
            "swe_runner.agents.openclaw.sandbox.run_command",
            return_value=_completed(["openclaw"], stdout=stdout),
        ):
            manager._check_agent_config(spec)


def test_remove_agent_containers_wraps_timeout_and_still_reaps_stale_containers(tmp_path: Path) -> None:
    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1", cli_path="openclaw")
    commands: list[list[str]] = []
    huge_stdout = b"X" * 10000 + b"RECREATE_STDOUT_TAIL"
    bad_utf8_stderr = b"\xff\xfe docker daemon stalled\n"

    def fake_run(cmd: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        commands.append(cmd)
        if cmd[0] == "openclaw":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=120, output=huge_stdout, stderr=bad_utf8_stderr)
        if cmd[:2] == ["docker", "ps"]:
            return _completed(cmd, stdout="cid-stale-timeout\n")
        return _completed(cmd)

    with (
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run),
        pytest.raises(RuntimeError) as exc_info,
    ):
        manager.remove_agent_containers("case-timeout-1")

    message = str(exc_info.value)
    assert "recreate" in message
    assert "case-timeout-1" in message
    assert "120s" in message
    assert "docker daemon stalled" in message
    assert "RECREATE_STDOUT_TAIL" in message
    assert "truncated" in message
    assert len(message) < 5000
    assert isinstance(exc_info.value.__cause__, subprocess.TimeoutExpired)
    assert ["docker", "rm", "-f", "cid-stale-timeout"] in commands

    # TimeoutExpired with empty/None partial streams produces a clean structured message.
    commands.clear()

    def fake_run_empty(cmd: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        commands.append(cmd)
        if cmd[0] == "openclaw":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=120.0, output=None, stderr=None)
        return _completed(cmd)

    with (
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run_empty),
        pytest.raises(RuntimeError) as empty_exc,
    ):
        manager.remove_agent_containers("case-timeout-2")

    assert str(empty_exc.value) == "OpenClaw sandbox recreate timed out for case-timeout-2 after 120s"


@pytest.mark.parametrize(
    ("os_exc", "detail"),
    [
        (FileNotFoundError("No such file or directory: 'openclaw'"), "No such file or directory"),
        (PermissionError("Permission denied"), "Permission denied"),
        (IsADirectoryError("Is a directory"), "Is a directory"),
    ],
)
def test_remove_agent_containers_wraps_oserror_and_still_reaps_stale_containers(
    tmp_path: Path,
    os_exc: OSError,
    detail: str,
) -> None:
    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1", cli_path="openclaw")
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        commands.append(cmd)
        if cmd[0] == "openclaw":
            raise os_exc
        if cmd[:2] == ["docker", "ps"]:
            return _completed(cmd, stdout="cid-stale-oserr\n")
        return _completed(cmd)

    with (
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run),
        pytest.raises(RuntimeError) as exc_info,
    ):
        manager.remove_agent_containers("case-oserr")

    message = str(exc_info.value)
    assert "recreate" in message
    assert "case-oserr" in message
    assert "openclaw" in message
    assert detail in message
    assert exc_info.value.__cause__ is os_exc
    assert ["docker", "rm", "-f", "cid-stale-oserr"] in commands


def test_check_agent_config_wraps_timeout_with_bounded_partial_streams(tmp_path: Path) -> None:
    spec = _spec(tmp_path, agent_id="case-explain-timeout")
    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1", cli_path="openclaw")

    huge_stderr = b"\xff\xfe" + (b"E" * 9000) + b"STDERR_END_MARKER"
    huge_stdout = (b"O" * 9000) + b"STDOUT_END_MARKER"
    timeout_exc = subprocess.TimeoutExpired(
        cmd=["openclaw", "--profile", "prof-1", "sandbox", "explain"],
        timeout=60,
        output=huge_stdout,
        stderr=huge_stderr,
    )

    with (
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=timeout_exc),
        pytest.raises(RuntimeError) as exc_info,
    ):
        manager._check_agent_config(spec)

    message = str(exc_info.value)
    assert "explain" in message
    assert "case-explain-timeout" in message
    assert "60s" in message
    assert "STDERR_END_MARKER" in message
    assert "STDOUT_END_MARKER" in message
    assert "truncated" in message
    assert len(message) < 5000
    assert exc_info.value.__cause__ is timeout_exc

    empty_timeout = subprocess.TimeoutExpired(cmd=["openclaw"], timeout=60, output="", stderr="")
    with (
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=empty_timeout),
        pytest.raises(RuntimeError) as empty_exc,
    ):
        manager._check_agent_config(spec)

    assert str(empty_exc.value) == "OpenClaw sandbox explain timed out for case-explain-timeout after 60s"


@pytest.mark.parametrize(
    ("os_exc", "detail"),
    [
        (FileNotFoundError("not found"), "not found"),
        (PermissionError("permission denied"), "permission denied"),
        (OSError("Exec format error"), "Exec format error"),
    ],
)
def test_check_agent_config_wraps_oserror_with_cli_diagnostics(
    tmp_path: Path,
    os_exc: OSError,
    detail: str,
) -> None:
    spec = _spec(tmp_path, agent_id="case-explain-oserr")
    manager = OpenClawSandboxManager(
        config_path=tmp_path / "openclaw.json",
        profile="prof-1",
        cli_path=tmp_path / "custom-openclaw",
    )

    with (
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=os_exc),
        pytest.raises(RuntimeError) as exc_info,
    ):
        manager._check_agent_config(spec)

    message = str(exc_info.value)
    assert "explain" in message
    assert "case-explain-oserr" in message
    assert "custom-openclaw" in message
    assert detail in message
    assert exc_info.value.__cause__ is os_exc


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell shim test")
def test_configure_end_to_end_with_posix_cli_shim_verbose_prefix_and_lifecycle_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_host_tokenless(tmp_path, monkeypatch)
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    config_path = profile_dir / "openclaw.json"
    config_path.write_text('{"agents": {"list": [{"id": "main", "default": true}]}}', encoding="utf-8")
    spec = _spec(tmp_path)

    ok_shim = tmp_path / "fake-openclaw-ok"
    ok_shim.write_text(
        "#!/bin/sh\n"
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "explain" ]; then\n'
        '    printf "\\357\\273\\277[tokenless] OpenClaw plugin registered\\n"\n'
        f'    printf \'{{"sandbox": {{"mode": "all", "backend": "docker", "workspaceRoot": "{spec.workspace_root}"}}}}\\n\'\n'
        '    printf "[tokenless] explain complete\\n"\n'
        "    exit 0\n"
        "  fi\n"
        "done\n"
        "exit 0\n",
        encoding="utf-8",
    )
    ok_shim.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1", cli_path=ok_shim, tokenless=True)
    with patch.object(OpenClawSandboxManager, "remove_stale_agent_containers"):
        manager.configure(spec)

    assert (Path(spec.workspace_root) / ".runner" / "tokenless" / "bin" / "tokenless").is_file()

    bad_mode_shim = tmp_path / "fake-openclaw-mode-off"
    bad_mode_shim.write_text(
        "#!/bin/sh\n"
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "explain" ]; then\n'
        '    printf "[tokenless] OpenClaw plugin registered\\n"\n'
        f'    printf \'{{"sandbox": {{"mode": "off", "backend": "docker", "workspaceRoot": "{spec.workspace_root}"}}}}\\n\'\n'
        "    exit 0\n"
        "  fi\n"
        "done\n"
        "exit 0\n",
        encoding="utf-8",
    )
    bad_mode_shim.chmod(0o755)
    failing_manager = OpenClawSandboxManager(
        config_path=config_path,
        profile="prof-1",
        cli_path=bad_mode_shim,
        tokenless=True,
    )

    class _PrepareAdapter(AgentAdapter):
        @property
        def name(self) -> str:
            return "openclaw"

        def prepare(self, instance: SWEInstance, settings: Settings) -> PreparedAgentRun:
            del instance, settings
            failing_manager.configure(spec)
            raise AssertionError("configure should have rejected mode='off'")

        def run(self, prepared: PreparedAgentRun) -> AgentResult:
            del prepared
            raise AssertionError("run should not be called")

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
    with patch.object(OpenClawSandboxManager, "remove_stale_agent_containers"):
        result = InstanceRunLifecycle(_PrepareAdapter(), Settings(), output_dir).run(instance)

    assert result.success is False
    saved = json.loads((output_dir / "results" / "django__django-13448.json").read_text(encoding="utf-8"))
    assert "sandbox.mode" in saved["error"]
    assert "django__django-13448" in saved["error"]
