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

"""Regression tests for per-case OpenClaw CLI environment isolation."""

from __future__ import annotations

import json
import os
import stat
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from swe_runner.agents.openclaw import config as openclaw_config
from swe_runner.agents.openclaw.adapter import OpenClawAdapter
from swe_runner.agents.openclaw.client import OpenClawClient
from swe_runner.agents.openclaw.sandbox import OpenClawSandboxManager, OpenClawSandboxSpec
from swe_runner.common.commands import CommandResult
from swe_runner.common.models import AgentConfig, OutputConfig, Settings, SWEInstance

_OPENCLAW_ENV_KEYS = (
    "OPENCLAW_CONFIG_PATH",
    "OPENCLAW_STATE_DIR",
    "OPENCLAW_HOME",
    "OPENCLAW_CONFIG",
)


def _pollute_openclaw_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    host_dir = tmp_path / "host-openclaw"
    host_dir.mkdir(parents=True, exist_ok=True)
    host_config = host_dir / "openclaw.json"
    host_config.write_text(
        json.dumps({"agents": {"list": [{"id": "main"}]}, "marker": "from-host-env"}),
        encoding="utf-8",
    )
    polluted = {
        "OPENCLAW_CONFIG_PATH": str(host_config),
        "OPENCLAW_STATE_DIR": str(host_dir),
        "OPENCLAW_HOME": str(tmp_path / "host-openclaw-home"),
        "OPENCLAW_CONFIG": str(tmp_path / "host-legacy-config.json"),
    }
    for key, value in polluted.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("SWE_RUNNER_UNRELATED_VAR", "keep-me")
    return polluted


def _write_env_recording_openclaw_stub(
    tmp_path: Path,
    log_path: Path,
    *,
    expected_workspace_root: Path | None = None,
) -> Path:
    stub = tmp_path / "openclaw-env-stub"
    ws_literal = json.dumps(str(expected_workspace_root) if expected_workspace_root is not None else "")
    body = textwrap.dedent(
        f"""\
        #!{sys.executable}
        import json
        import os
        import sys
        from pathlib import Path

        record = {{
            "argv": sys.argv[1:],
            "env": {{
                key: os.environ.get(key)
                for key in (
                    "OPENCLAW_CONFIG_PATH",
                    "OPENCLAW_STATE_DIR",
                    "OPENCLAW_HOME",
                    "OPENCLAW_CONFIG",
                    "SWE_RUNNER_UNRELATED_VAR",
                )
            }},
        }}
        log_file = Path({json.dumps(str(log_path))})
        with log_file.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\\n")

        if "explain" in sys.argv:
            print(json.dumps({{"sandbox": {{"workspaceRoot": {ws_literal}}}}}))
        elif "agent" in sys.argv:
            print(json.dumps({{"payload": {{"rawOutput": "stub-ok"}}}}))
        """
    )
    stub.write_text(body, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return stub


def _read_stub_records(log_path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _make_spec(tmp_path: Path, *, agent_id: str = "django__django-13448") -> OpenClawSandboxSpec:
    workspace = tmp_path / "workspace"
    testbed_dir = workspace / "repo"
    testbed_dir.mkdir(parents=True, exist_ok=True)
    return OpenClawSandboxSpec(
        agent_id=agent_id,
        image_name="swebench/django-13448:latest",
        workspace_root=workspace / "openclaw-workspace",
        testbed_dir=testbed_dir,
    )


def _make_instance(instance_id: str = "django__django-13448") -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id,
        repo="django/django",
        version="1",
        base_commit="abc123",
        problem_statement="Fix it",
        patch="",
        test_patch="",
    )


# ---------------------------------------------------------------------------
# build_openclaw_profile_env
# ---------------------------------------------------------------------------


def test_build_openclaw_profile_env_scrubs_inherited_vars_without_mutating_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    polluted = _pollute_openclaw_env(monkeypatch, tmp_path)

    env = openclaw_config.build_openclaw_profile_env()

    for key in _OPENCLAW_ENV_KEYS:
        assert key not in env
        assert os.environ[key] == polluted[key]
    assert env["SWE_RUNNER_UNRELATED_VAR"] == "keep-me"

    caller_base = {**polluted, "CUSTOM": "yes"}
    snapshot = dict(caller_base)
    from_base = openclaw_config.build_openclaw_profile_env(base_env=caller_base)
    assert caller_base == snapshot
    assert from_base == {"CUSTOM": "yes"}


def test_build_openclaw_profile_env_pins_config_and_state_dir_combinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    polluted = _pollute_openclaw_env(monkeypatch, tmp_path)
    profile_dir = tmp_path / "profile-a"
    profile_dir.mkdir()
    config_path = profile_dir / "openclaw.json"
    config_path.write_text("{}", encoding="utf-8")
    custom_state = tmp_path / "custom-state"
    custom_state.mkdir()

    # config_path only -> defaults OPENCLAW_STATE_DIR to resolved_config.parent
    env_from_cfg = openclaw_config.build_openclaw_profile_env(config_path=config_path, base_env=polluted)
    assert env_from_cfg["OPENCLAW_CONFIG_PATH"] == str(config_path)
    assert env_from_cfg["OPENCLAW_STATE_DIR"] == str(profile_dir)
    assert "OPENCLAW_HOME" not in env_from_cfg
    assert "OPENCLAW_CONFIG" not in env_from_cfg

    # both config_path and explicit state_dir
    env_both = openclaw_config.build_openclaw_profile_env(
        config_path=config_path,
        state_dir=custom_state,
        base_env=polluted,
    )
    assert env_both["OPENCLAW_CONFIG_PATH"] == str(config_path)
    assert env_both["OPENCLAW_STATE_DIR"] == str(custom_state)
    assert "OPENCLAW_HOME" not in env_both
    assert "OPENCLAW_CONFIG" not in env_both

    # state_dir only -> pins OPENCLAW_STATE_DIR and leaves OPENCLAW_CONFIG_PATH scrubbed
    env_state_only = openclaw_config.build_openclaw_profile_env(state_dir=custom_state, base_env=polluted)
    assert "OPENCLAW_CONFIG_PATH" not in env_state_only
    assert env_state_only["OPENCLAW_STATE_DIR"] == str(custom_state)
    assert "OPENCLAW_HOME" not in env_state_only
    assert "OPENCLAW_CONFIG" not in env_state_only


def test_build_openclaw_profile_env_resolves_relative_tilde_and_rejects_invalid_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)

    rel_env = openclaw_config.build_openclaw_profile_env(config_path="rel-profile/openclaw.json", base_env={})
    assert rel_env["OPENCLAW_CONFIG_PATH"] == str(tmp_path / "rel-profile" / "openclaw.json")
    assert rel_env["OPENCLAW_STATE_DIR"] == str(tmp_path / "rel-profile")

    tilde_env = openclaw_config.build_openclaw_profile_env(config_path="~/case/openclaw.json", base_env={})
    assert tilde_env["OPENCLAW_CONFIG_PATH"] == str(home / "case" / "openclaw.json")
    assert tilde_env["OPENCLAW_STATE_DIR"] == str(home / "case")

    anchored_env = openclaw_config.build_openclaw_profile_env(config_path="./~/case/openclaw.json", base_env={})
    assert anchored_env["OPENCLAW_CONFIG_PATH"] == str(tmp_path / "~" / "case" / "openclaw.json")
    assert anchored_env["OPENCLAW_STATE_DIR"] == str(tmp_path / "~" / "case")

    blocker = tmp_path / "blocker-file"
    blocker.write_text("x", encoding="utf-8")
    existing_dir = tmp_path / "existing-dir"
    existing_dir.mkdir()

    for bad_cfg in (
        "",
        "   ",
        "bad\x00cfg.json",
        "bad\u0085cfg.json",
        existing_dir,
        f"{tmp_path / 'cfg.json'}{os.sep}",
    ):
        with pytest.raises(ValueError):
            openclaw_config.build_openclaw_profile_env(config_path=bad_cfg, base_env={})

    for bad_state in ("", "   ", "bad\x00state", "bad\u009bstate", blocker):
        with pytest.raises(ValueError):
            openclaw_config.build_openclaw_profile_env(state_dir=bad_state, base_env={})

    if sys.platform != "win32":
        broken_cfg = tmp_path / "broken-cfg.json"
        broken_cfg.symlink_to(tmp_path / "missing-cfg.json")
        with pytest.raises(ValueError, match="broken symlink"):
            openclaw_config.build_openclaw_profile_env(config_path=broken_cfg, base_env={})

        broken_state = tmp_path / "broken-state"
        broken_state.symlink_to(tmp_path / "missing-state")
        with pytest.raises(ValueError, match="broken symlink"):
            openclaw_config.build_openclaw_profile_env(state_dir=broken_state, base_env={})

    monkeypatch.setenv("HOME", "")
    monkeypatch.setenv("USERPROFILE", "")
    with pytest.raises(ValueError):
        openclaw_config.build_openclaw_profile_env(config_path="~/missing-home/openclaw.json", base_env={})


# ---------------------------------------------------------------------------
# OpenClawSandboxManager
# ---------------------------------------------------------------------------


def test_sandbox_manager_pins_profile_env_on_openclaw_calls_and_leaves_docker_env_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pollute_openclaw_env(monkeypatch, tmp_path)
    profile_dir = tmp_path / "case-profile"
    profile_dir.mkdir()
    config_path = profile_dir / "openclaw.json"
    config_path.write_text(json.dumps({"agents": {"list": [{"id": "main"}]}}), encoding="utf-8")
    spec = _make_spec(tmp_path)

    calls: list[tuple[list[str], object]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> CommandResult:
        calls.append((list(cmd), kwargs.get("env")))
        if cmd[:2] == ["docker", "ps"]:
            return CommandResult(args=tuple(cmd), returncode=0, stdout="cid-1\n", stderr="")
        if "explain" in cmd:
            return CommandResult(
                args=tuple(cmd),
                returncode=0,
                stdout=json.dumps({"sandbox": {"workspaceRoot": str(spec.workspace_root)}}),
                stderr="",
            )
        return CommandResult(args=tuple(cmd), returncode=0, stdout="", stderr="")

    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1", cli_path="openclaw")
    with patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run):
        manager.configure(spec)

    openclaw_calls = [(cmd, env) for cmd, env in calls if cmd[0] == "openclaw"]
    docker_calls = [(cmd, env) for cmd, env in calls if cmd[0] == "docker"]

    assert [cmd[3:5] for cmd, _ in openclaw_calls] == [["sandbox", "recreate"], ["sandbox", "explain"]]
    for _, env in openclaw_calls:
        assert isinstance(env, dict)
        assert env["OPENCLAW_CONFIG_PATH"] == str(config_path)
        assert env["OPENCLAW_STATE_DIR"] == str(profile_dir)
        assert "OPENCLAW_HOME" not in env
        assert "OPENCLAW_CONFIG" not in env
        assert env["SWE_RUNNER_UNRELATED_VAR"] == "keep-me"

    assert len(docker_calls) == 2
    assert all(env is None for _, env in docker_calls)


@pytest.mark.skipif(sys.platform == "win32", reason="stub CLI requires POSIX exec")
def test_sandbox_manager_real_subprocess_isolates_openclaw_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    polluted = _pollute_openclaw_env(monkeypatch, tmp_path)
    profile_dir = tmp_path / "case-profile"
    profile_dir.mkdir()
    config_path = profile_dir / "openclaw.json"
    config_path.write_text(json.dumps({"agents": {"list": [{"id": "main"}]}}), encoding="utf-8")
    spec = _make_spec(tmp_path)
    log_path = tmp_path / "sandbox-cli.jsonl"
    stub = _write_env_recording_openclaw_stub(tmp_path, log_path, expected_workspace_root=spec.workspace_root)

    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1", cli_path=stub)
    with patch.object(manager, "remove_stale_agent_containers"):
        manager.configure(spec)
        manager.remove_agent_containers(spec.agent_id)

    records = _read_stub_records(log_path)
    assert len(records) == 3
    assert [r["argv"][2:4] for r in records] == [
        ["sandbox", "recreate"],
        ["sandbox", "explain"],
        ["sandbox", "recreate"],
    ]
    for record in records:
        assert record["env"] == {
            "OPENCLAW_CONFIG_PATH": str(config_path),
            "OPENCLAW_STATE_DIR": str(profile_dir),
            "OPENCLAW_HOME": None,
            "OPENCLAW_CONFIG": None,
            "SWE_RUNNER_UNRELATED_VAR": "keep-me",
        }
    for key, value in polluted.items():
        assert os.environ[key] == value


# ---------------------------------------------------------------------------
# OpenClawClient
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="stub CLI requires POSIX exec")
def test_openclaw_client_pins_profile_env_and_scrubs_inherited_host_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    polluted = _pollute_openclaw_env(monkeypatch, tmp_path)
    profile_dir = tmp_path / "case-profile"
    profile_dir.mkdir()
    config_path = profile_dir / "openclaw.json"
    config_path.write_text("{}", encoding="utf-8")
    alt_state = tmp_path / "alt-state"
    alt_state.mkdir()

    log_path = tmp_path / "client-cli.jsonl"
    stub = _write_env_recording_openclaw_stub(tmp_path, log_path)

    # 1. Both config_path and state_dir
    out_both = OpenClawClient(
        profile="prof-1",
        agent_id="agent-1",
        cli_path=stub,
        config_path=config_path,
        state_dir=alt_state,
    ).run_prompt("fix", session_id="sess-1", timeout=30, max_steps=0)
    assert out_both.returncode == 0

    # 2. config_path only -> state dir defaults to config_path.parent
    out_cfg = OpenClawClient(
        profile="prof-1",
        agent_id="agent-1",
        cli_path=stub,
        config_path=config_path,
    ).run_prompt("fix", session_id="sess-2", timeout=30, max_steps=0)
    assert out_cfg.returncode == 0

    # 3. Neither config_path nor state_dir -> still scrubs all 4 host OPENCLAW_* vars
    out_bare = OpenClawClient(
        profile="prof-1",
        agent_id="agent-1",
        cli_path=stub,
    ).run_prompt("fix", session_id="sess-3", timeout=30, max_steps=0)
    assert out_bare.returncode == 0

    records = _read_stub_records(log_path)
    assert len(records) == 3
    assert records[0]["env"] == {
        "OPENCLAW_CONFIG_PATH": str(config_path),
        "OPENCLAW_STATE_DIR": str(alt_state),
        "OPENCLAW_HOME": None,
        "OPENCLAW_CONFIG": None,
        "SWE_RUNNER_UNRELATED_VAR": "keep-me",
    }
    assert records[1]["env"] == {
        "OPENCLAW_CONFIG_PATH": str(config_path),
        "OPENCLAW_STATE_DIR": str(profile_dir),
        "OPENCLAW_HOME": None,
        "OPENCLAW_CONFIG": None,
        "SWE_RUNNER_UNRELATED_VAR": "keep-me",
    }
    assert records[2]["env"] == {
        "OPENCLAW_CONFIG_PATH": None,
        "OPENCLAW_STATE_DIR": None,
        "OPENCLAW_HOME": None,
        "OPENCLAW_CONFIG": None,
        "SWE_RUNNER_UNRELATED_VAR": "keep-me",
    }
    for key, value in polluted.items():
        assert os.environ[key] == value


def test_openclaw_client_validates_optional_config_path_and_state_dir(tmp_path: Path) -> None:
    existing_dir = tmp_path / "dir"
    existing_dir.mkdir()
    existing_file = tmp_path / "file.txt"
    existing_file.write_text("x", encoding="utf-8")

    for bad_cfg in ("", "   ", "bad\x00cfg.json", "bad\u0085cfg.json", existing_dir):
        with pytest.raises(ValueError):
            OpenClawClient(profile="prof-1", agent_id="agent-1", config_path=bad_cfg)

    for bad_state in ("", "   ", "bad\x00state", "bad\u0085state", existing_file):
        with pytest.raises(ValueError):
            OpenClawClient(profile="prof-1", agent_id="agent-1", state_dir=bad_state)


# ---------------------------------------------------------------------------
# OpenClawAdapter
# ---------------------------------------------------------------------------


def test_adapter_run_forwards_profile_config_and_state_dir_to_client_when_present(tmp_path: Path) -> None:
    profile_dir = tmp_path / "openclaw-profiles" / "case-1"
    profile_dir.mkdir(parents=True)
    config_path = profile_dir / "openclaw.json"
    config_path.write_text("{}", encoding="utf-8")

    agent = OpenClawAdapter()

    # Both config_path and profile_dir present
    prepared_both = MagicMock()
    prepared_both.prompt = "fix"
    prepared_both.timeout = 60
    prepared_both.max_turns = 10
    prepared_both.instance.instance_id = "case-1"
    prepared_both.metadata = {
        "agent_id": "case-1",
        "session_id": "sess-1",
        "openclaw_profile": "swebench-case-1",
        "openclaw_profile_dir": str(profile_dir),
        "openclaw_config_path": str(config_path),
    }
    with patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls:
        mock_client = mock_client_cls.return_value
        mock_client.run_prompt.return_value.returncode = 0
        mock_client.run_prompt.return_value.raw_output = "ok"
        mock_client.run_prompt.return_value.duration_seconds = 0.5
        mock_client.run_prompt.return_value.error = None
        agent.run(prepared_both)
    mock_client_cls.assert_called_once_with(
        profile="swebench-case-1",
        agent_id="case-1",
        cli_path="openclaw",
        config_path=config_path,
        state_dir=profile_dir,
    )

    # Only config_path present
    prepared_cfg_only = MagicMock()
    prepared_cfg_only.prompt = "fix"
    prepared_cfg_only.timeout = 60
    prepared_cfg_only.max_turns = 10
    prepared_cfg_only.instance.instance_id = "case-1"
    prepared_cfg_only.metadata = {
        "agent_id": "case-1",
        "session_id": "sess-1",
        "openclaw_profile": "swebench-case-1",
        "openclaw_config_path": str(config_path),
    }
    with patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls:
        mock_client = mock_client_cls.return_value
        mock_client.run_prompt.return_value.returncode = 0
        mock_client.run_prompt.return_value.raw_output = "ok"
        mock_client.run_prompt.return_value.duration_seconds = 0.5
        mock_client.run_prompt.return_value.error = None
        agent.run(prepared_cfg_only)
    mock_client_cls.assert_called_once_with(
        profile="swebench-case-1",
        agent_id="case-1",
        cli_path="openclaw",
        config_path=config_path,
    )

    # Only profile_dir present
    prepared_dir_only = MagicMock()
    prepared_dir_only.prompt = "fix"
    prepared_dir_only.timeout = 60
    prepared_dir_only.max_turns = 10
    prepared_dir_only.instance.instance_id = "case-1"
    prepared_dir_only.metadata = {
        "agent_id": "case-1",
        "session_id": "sess-1",
        "openclaw_profile": "swebench-case-1",
        "openclaw_profile_dir": str(profile_dir),
    }
    with patch("swe_runner.agents.openclaw.adapter.OpenClawClient") as mock_client_cls:
        mock_client = mock_client_cls.return_value
        mock_client.run_prompt.return_value.returncode = 0
        mock_client.run_prompt.return_value.raw_output = "ok"
        mock_client.run_prompt.return_value.duration_seconds = 0.5
        mock_client.run_prompt.return_value.error = None
        agent.run(prepared_dir_only)
    mock_client_cls.assert_called_once_with(
        profile="swebench-case-1",
        agent_id="case-1",
        cli_path="openclaw",
        state_dir=profile_dir,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="stub CLI requires POSIX exec")
def test_adapter_prepare_run_cleanup_pins_per_case_env_under_polluted_host_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    polluted = _pollute_openclaw_env(monkeypatch, tmp_path)
    workspace_root = tmp_path / "workspace"
    openclaw_workspace_root = workspace_root / "openclaw-workspace"
    work_dir = workspace_root / "repo"
    link_root = tmp_path / "links"
    link_root.mkdir()
    log_path = tmp_path / "adapter-e2e-cli.jsonl"
    stub = _write_env_recording_openclaw_stub(
        tmp_path,
        log_path,
        expected_workspace_root=openclaw_workspace_root,
    )

    def fake_prepare_workspace(*args: object, **kwargs: object) -> Path:
        del args, kwargs
        work_dir.mkdir(parents=True, exist_ok=True)
        return work_dir

    settings = Settings(
        agent=AgentConfig(name="openclaw", timeout=30, step_limit=10, workers=1),
        output=OutputConfig(output_dir=tmp_path / "run"),
    )
    adapter = OpenClawAdapter(cli_path=stub, profile_link_root=link_root)

    with (
        patch("swe_runner.agents.openclaw.adapter.default_workspace_root", return_value=workspace_root),
        patch("swe_runner.agents.openclaw.adapter.prepare_workspace_from_image", side_effect=fake_prepare_workspace),
        patch("swe_runner.agents.openclaw.adapter.get_git_revision", return_value="base-rev"),
        patch("swe_runner.agents.openclaw.adapter.build_openclaw_prompt", return_value="fix the bug"),
        patch.object(OpenClawSandboxManager, "remove_stale_agent_containers"),
    ):
        prepared = adapter.prepare(_make_instance(), settings)
        result = adapter.run(prepared)
        prepared.cleanup()

    assert result.success is True

    # Host base config from OPENCLAW_CONFIG_PATH was copied into the per-case profile.
    per_case_config = Path(prepared.metadata["openclaw_config_path"])
    per_case_dir = Path(prepared.metadata["openclaw_profile_dir"])
    copied_cfg = json.loads(per_case_config.read_text(encoding="utf-8"))
    assert copied_cfg["marker"] == "from-host-env"

    # Every OpenClaw CLI subprocess (prepare recreate, prepare explain, run agent, cleanup recreate)
    # received the per-case pinned config/state paths and no leaked host OPENCLAW_* vars.
    records = _read_stub_records(log_path)
    assert len(records) == 4
    assert [r["argv"][2:4] for r in records] == [
        ["sandbox", "recreate"],
        ["sandbox", "explain"],
        ["agent", "--local"],
        ["sandbox", "recreate"],
    ]
    for record in records:
        assert record["env"] == {
            "OPENCLAW_CONFIG_PATH": str(per_case_config),
            "OPENCLAW_STATE_DIR": str(per_case_dir),
            "OPENCLAW_HOME": None,
            "OPENCLAW_CONFIG": None,
            "SWE_RUNNER_UNRELATED_VAR": "keep-me",
        }
    for key, value in polluted.items():
        assert os.environ[key] == value


@pytest.mark.skipif(sys.platform == "win32", reason="stub CLI requires POSIX exec")
def test_adapter_run_without_profile_paths_in_metadata_still_scrubs_host_openclaw_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    polluted = _pollute_openclaw_env(monkeypatch, tmp_path)
    log_path = tmp_path / "adapter-synthetic-cli.jsonl"
    stub = _write_env_recording_openclaw_stub(tmp_path, log_path)

    prepared = MagicMock()
    prepared.prompt = "fix"
    prepared.timeout = 30
    prepared.max_turns = 10
    prepared.instance.instance_id = "case-synthetic"
    prepared.settings.output.output_dir = tmp_path / "run"
    prepared.metadata = {
        "agent_id": "swebench",
        "session_id": "sess-synthetic",
        "openclaw_profile": "swebench-case-synthetic",
    }

    result = OpenClawAdapter(cli_path=stub).run(prepared)
    assert result.success is True

    records = _read_stub_records(log_path)
    assert len(records) == 1
    assert records[0]["env"] == {
        "OPENCLAW_CONFIG_PATH": None,
        "OPENCLAW_STATE_DIR": None,
        "OPENCLAW_HOME": None,
        "OPENCLAW_CONFIG": None,
        "SWE_RUNNER_UNRELATED_VAR": "keep-me",
    }
    for key, value in polluted.items():
        assert os.environ[key] == value
