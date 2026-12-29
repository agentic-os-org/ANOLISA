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

"""Regression tests for OpenClaw config loading, profile preparation, and sandbox serialization."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents import AgentEnvironmentError
from swe_runner.agents.openclaw import config as openclaw_config
from swe_runner.agents.openclaw.config import (
    load_openclaw_config,
    resolve_openclaw_config_path,
    resolve_openclaw_config_path_from_env,
)
from swe_runner.agents.openclaw.profile import OpenClawCaseProfileManager
from swe_runner.agents.openclaw.sandbox import (
    OpenClawSandboxManager,
    OpenClawSandboxSpec,
    _configure_arm_plugins,
    validate_staged_openclaw_profile,
)
from swe_runner.common.commands import CommandResult


def _make_spec(tmp_path: Path, *, agent_id: str = "django__django-13448") -> OpenClawSandboxSpec:
    workspace = tmp_path / "workspace"
    testbed_dir = workspace / "repo"
    testbed_dir.mkdir(parents=True)
    return OpenClawSandboxSpec(
        agent_id=agent_id,
        image_name="swebench/django-13448:latest",
        workspace_root=workspace / "openclaw-workspace",
        testbed_dir=testbed_dir,
    )


def _fake_explain_run(spec: OpenClawSandboxSpec):
    def fake_run(cmd: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        if cmd[:2] == ["openclaw", "--profile"] and "explain" in cmd:
            return CommandResult(
                args=tuple(cmd),
                returncode=0,
                stdout=json.dumps({"sandbox": {"workspaceRoot": str(spec.workspace_root)}}),
                stderr="",
            )
        return CommandResult(args=tuple(cmd), returncode=0, stdout="", stderr="")

    return fake_run


# ---------------------------------------------------------------------------
# config.py: whitespace env var + non-UTF-8 / directory read errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw_env", ["   ", "\t\n"])
def test_resolve_openclaw_config_path_ignores_whitespace_env_var(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_env: str
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", raw_env)

    resolved = resolve_openclaw_config_path()

    assert resolved == home / ".openclaw" / "openclaw.json"


def test_resolve_openclaw_config_path_preserves_surrounding_env_spaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", " config.json ")

    resolved = resolve_openclaw_config_path()
    assert resolved == Path(" config.json ")
    assert resolved != Path("config.json")


def test_resolve_openclaw_config_path_from_env_handles_blank_tilde_and_nul(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENCLAW_CONFIG_PATH", raising=False)
    assert resolve_openclaw_config_path_from_env() is None
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "  \t\n  ")
    assert resolve_openclaw_config_path_from_env() is None
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "~/env-openclaw.json")
    assert resolve_openclaw_config_path_from_env() == home / "env-openclaw.json"
    real_getenv = openclaw_config.os.getenv
    monkeypatch.setattr(
        openclaw_config.os,
        "getenv",
        lambda name, default=None: "bad\x00cfg" if name == "OPENCLAW_CONFIG_PATH" else real_getenv(name, default),
    )
    with pytest.raises(RuntimeError, match="Invalid OPENCLAW_CONFIG_PATH"):
        resolve_openclaw_config_path_from_env()


def test_load_openclaw_config_wraps_invalid_utf8_and_directory_in_runtime_error(tmp_path: Path) -> None:
    bad_utf8 = tmp_path / "bad.json"
    bad_utf8.write_bytes(b"\xff\xfe{}")

    with pytest.raises(RuntimeError, match="Failed to read OpenClaw config") as utf8_exc:
        load_openclaw_config(bad_utf8)
    assert isinstance(utf8_exc.value.__cause__, UnicodeDecodeError)

    dir_path = tmp_path / "config-dir"
    dir_path.mkdir()

    with pytest.raises(RuntimeError, match="Failed to read OpenClaw config") as dir_exc:
        load_openclaw_config(dir_path)
    assert isinstance(dir_exc.value.__cause__, OSError)


# ---------------------------------------------------------------------------
# profile.py: directory base config + missing profile_link_root parent dir
# ---------------------------------------------------------------------------


def test_profile_manager_rejects_directory_base_config_as_environment_error(tmp_path: Path) -> None:
    dir_cfg = tmp_path / "base-dir"
    dir_cfg.mkdir()
    manager = OpenClawCaseProfileManager(
        output_dir=tmp_path / "runs",
        base_config_path=dir_cfg,
        profile_link_root=tmp_path / "links",
    )

    with pytest.raises(AgentEnvironmentError, match="is not a file"):
        manager.prepare("case-dir-base")

    assert not (tmp_path / "runs" / "openclaw-profiles" / "case-dir-base").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation requires platform privileges")
def test_profile_manager_creates_missing_profile_link_root_directory(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    base.write_text('{"agents": {"list": []}}', encoding="utf-8")
    missing_link_root = tmp_path / "nested" / "home"
    assert not missing_link_root.exists()

    manager = OpenClawCaseProfileManager(
        output_dir=tmp_path / "runs",
        base_config_path=base,
        profile_link_root=missing_link_root,
    )

    profile = manager.prepare("case-new-root")

    assert missing_link_root.is_dir()
    assert profile.link_path.is_symlink()
    assert profile.link_path.resolve() == profile.directory.resolve()


def test_profile_manager_rejects_missing_env_base_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", f"  {tmp_path / 'missing-env-openclaw.json'}  ")
    manager = OpenClawCaseProfileManager(output_dir=tmp_path / "runs", profile_link_root=tmp_path / "links")
    with pytest.raises(AgentEnvironmentError, match="OpenClaw base config not found"):
        manager.prepare("case-env-missing")
    assert not (tmp_path / "runs" / "openclaw-profiles" / "case-env-missing").exists()


def test_profile_manager_uses_empty_config_when_env_base_config_is_blank(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "   ")
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "empty-state"))
    manager = OpenClawCaseProfileManager(output_dir=tmp_path / "runs", profile_link_root=tmp_path / "links")
    monkeypatch.setattr(manager, "_ensure_profile_link", lambda _link, _target: False)
    profile = manager.prepare("case-blank-env")
    assert json.loads(profile.config_path.read_text(encoding="utf-8")) == {}


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation requires platform privileges")
@pytest.mark.parametrize("source_mode", ["default", "env", "explicit"])
def test_profile_manager_rejects_broken_symlink_base_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_mode: str
) -> None:
    monkeypatch.delenv("OPENCLAW_CONFIG_PATH", raising=False)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(state_dir))
    broken_link = state_dir / "openclaw.json" if source_mode == "default" else tmp_path / f"{source_mode}-broken.json"
    broken_link.symlink_to(tmp_path / "does-not-exist.json")
    base_config_path = broken_link if source_mode == "explicit" else None
    if source_mode == "env":
        monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(broken_link))
    manager = OpenClawCaseProfileManager(
        output_dir=tmp_path / "runs", base_config_path=base_config_path, profile_link_root=tmp_path / "links"
    )
    with pytest.raises(RuntimeError, match="broken symlink"):
        manager.resolve_base_config_path()
    with pytest.raises(AgentEnvironmentError, match="broken symlink") as error:
        manager.prepare(f"case-broken-{source_mode}")
    assert str(broken_link) in str(error.value)
    assert isinstance(error.value.__cause__, RuntimeError)
    assert not list((tmp_path / "runs").glob(".profile-*"))
    assert not (tmp_path / "runs" / "openclaw-profiles" / f"case-broken-{source_mode}").exists()


# ---------------------------------------------------------------------------
# sandbox.py: non-dict plugins.slots, non-finite JSON5/sampling values, atomic writes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw_slots", ['"headroom"', "[]", "42"])
def test_release_context_engine_slot_rejects_malformed_plugins_slots_on_baseline(
    tmp_path: Path, raw_slots: str
) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    raw_config = f'{{"agents": {{"list": []}}, "plugins": {{"slots": {raw_slots}}}}}'
    (staged / "openclaw.json").write_text(raw_config, encoding="utf-8")

    with pytest.raises(RuntimeError, match="plugins.slots must be an object"):
        validate_staged_openclaw_profile(staged)

    config_path = tmp_path / "openclaw.json"
    config_path.write_text(raw_config, encoding="utf-8")
    spec = _make_spec(tmp_path)
    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1")

    with (
        patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=_fake_explain_run(spec)),
        pytest.raises(RuntimeError, match="plugins.slots must be an object"),
    ):
        manager.configure(spec)


@pytest.mark.parametrize(
    ("raw_config", "kwargs", "expected_match"),
    [
        ("{agents: {list: []}, extra: NaN}", {}, "non-JSON-compliant"),
        ("{agents: {list: []}, extra: Infinity}", {}, "non-JSON-compliant"),
        ('{"agents": {"list": []}}', {"temperature": math.nan}, "temperature must be a finite number"),
        ('{"agents": {"list": []}}', {"temperature": math.inf}, "temperature must be a finite number"),
        ('{"agents": {"list": []}}', {"temperature": True}, "temperature must be a finite number"),
        ('{"agents": {"list": []}}', {"seed": False}, "seed must be an integer"),
    ],
)
def test_sandbox_rejects_non_finite_json5_and_invalid_sampling_overrides(
    tmp_path: Path, raw_config: str, kwargs: dict[str, object], expected_match: str
) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "openclaw.json").write_text(raw_config, encoding="utf-8")

    with pytest.raises(RuntimeError, match=expected_match):
        validate_staged_openclaw_profile(staged, **kwargs)  # type: ignore[arg-type]


def test_sandbox_write_config_cleans_up_temp_file_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "openclaw.json"
    original_text = '{"agents": {"list": [{"id": "main"}]}}'
    config_path.write_text(original_text, encoding="utf-8")
    spec = _make_spec(tmp_path)
    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1")

    def fail_replace(self_path: Path, target: Path) -> Path:
        if target == config_path:
            raise OSError("simulated replace failure")
        return self_path

    monkeypatch.setattr(Path, "replace", fail_replace)

    with pytest.raises(OSError, match="simulated replace failure"):
        manager.configure(spec)

    assert config_path.read_text(encoding="utf-8") == original_text
    assert list(tmp_path.glob("*.tmp")) == []


def test_sandbox_configure_preserves_valid_null_slots_and_json5_comments(tmp_path: Path) -> None:
    """Counterexample: valid JSON5 with comments and explicit null plugins.slots stays accepted."""
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(
        '// host config comment\n{"agents": {"list": []}, "plugins": {"slots": null},}\n',
        encoding="utf-8",
    )
    spec = _make_spec(tmp_path)
    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1", temperature=0.0, seed=0)

    with patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=_fake_explain_run(spec)):
        manager.configure(spec)

    written = json.loads(config_path.read_text(encoding="utf-8"))
    assert written["agents"]["defaults"]["params"] == {"temperature": 0.0, "top_p": 1, "seed": 0}
    assert written["plugins"]["slots"] is None
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.parametrize(
    ("tokenless", "headroom", "expected_slots"),
    [
        (False, False, None),
        (True, False, None),
        (False, True, {"contextEngine": "headroom"}),
    ],
)
def test_configure_arm_plugins_treats_null_slots_as_an_empty_slot_map(
    tokenless: bool, headroom: bool, expected_slots: dict[str, str] | None
) -> None:
    config: dict[str, object] = {"agents": {"list": []}, "plugins": {"slots": None}}

    _configure_arm_plugins(config, tokenless=tokenless, headroom=headroom)

    plugins = config["plugins"]
    assert isinstance(plugins, dict)
    assert plugins["slots"] == expected_slots
