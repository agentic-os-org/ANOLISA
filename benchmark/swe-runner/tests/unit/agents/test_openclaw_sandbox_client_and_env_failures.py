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

"""Regression tests for OpenClaw config, sandbox, client, and env-check failure modes."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.agents import (
    AGENT_DESCRIPTOR_REGISTRY,
    AgentDescriptor,
    AgentEnvironmentError,
    AgentNotFoundError,
    AgentTimeoutError,
    register_agent_descriptor,
)
from swe_runner.agents.env_checks import check_agent_binary, check_disk_space, check_docker_available
from swe_runner.agents.openclaw import sandbox as sandbox_mod
from swe_runner.agents.openclaw.client import OpenClawClient
from swe_runner.agents.openclaw.config import load_openclaw_config, resolve_openclaw_config_path
from swe_runner.agents.openclaw.sandbox import (
    OpenClawSandboxManager,
    OpenClawSandboxSpec,
    validate_staged_openclaw_profile,
)
from swe_runner.common.commands import CommandResult


def _spec(
    tmp_path: Path,
    *,
    agent_id: str = "django__django-13448",
    image_name: str = "swebench/django-13448:latest",
    create_testbed: bool = True,
    agents_text: str | None = None,
) -> OpenClawSandboxSpec:
    workspace = tmp_path / "workspace"
    testbed_dir = workspace / "repo"
    if create_testbed:
        testbed_dir.mkdir(parents=True, exist_ok=True)
    return OpenClawSandboxSpec(
        agent_id=agent_id,
        image_name=image_name,
        workspace_root=workspace / "openclaw-workspace",
        testbed_dir=testbed_dir,
        agents_text=agents_text,
    )


def _completed(cmd: list[str], stdout: str = "", stderr: str = "", returncode: int = 0) -> CommandResult:
    return CommandResult(args=tuple(cmd), returncode=returncode, stdout=stdout, stderr=stderr)


def _plugin_extensions_dir(tmp_path: Path, *plugin_ids: str) -> Path:
    extensions_dir = tmp_path / "host-openclaw-extensions"
    for plugin_id in plugin_ids:
        ext_dir = extensions_dir / plugin_id
        ext_dir.mkdir(parents=True, exist_ok=True)
        (ext_dir / "openclaw.plugin.json").write_text(f'{{"id":"{plugin_id}"}}', encoding="utf-8")
    return extensions_dir


def _make_executable(path: Path, content: str = "#!/bin/sh\necho ok\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


# ---------------------------------------------------------------------------
# config.py regressions
# ---------------------------------------------------------------------------


def test_resolve_openclaw_config_path_preserves_env_spaces_and_rejects_bad_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", "   \t\n  ")
    assert resolve_openclaw_config_path() == home / ".openclaw" / "openclaw.json"

    custom = tmp_path / "custom.json"
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(custom))
    assert resolve_openclaw_config_path() == custom

    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", " config.json ")
    assert resolve_openclaw_config_path() == Path(" config.json ")
    assert resolve_openclaw_config_path() != Path("config.json")

    for bad_path in (Path("   "), Path("bad\x00path.json")):
        with pytest.raises(RuntimeError, match="Invalid OpenClaw config path"):
            resolve_openclaw_config_path(bad_path)


def test_load_openclaw_config_rejects_directory_invalid_utf8_recursion_and_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "dir-openclaw.json"
    cfg_dir.mkdir()
    with pytest.raises(RuntimeError, match="Failed to read OpenClaw config") as dir_exc:
        load_openclaw_config(cfg_dir)
    assert isinstance(dir_exc.value.__cause__, OSError)

    bad_utf8 = tmp_path / "bad-utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    with pytest.raises(RuntimeError, match="Failed to read OpenClaw config") as utf8_exc:
        load_openclaw_config(bad_utf8)
    assert isinstance(utf8_exc.value.__cause__, UnicodeDecodeError)

    deep = tmp_path / "deep.json"
    depth = sys.getrecursionlimit() + 500
    deep.write_text("[" * depth + "]" * depth, encoding="utf-8")
    with pytest.raises(RuntimeError, match="Invalid OpenClaw config in"):
        load_openclaw_config(deep)

    unreadable = tmp_path / "unreadable.json"
    unreadable.write_text('{"agents": {}}', encoding="utf-8")
    real_read_text = Path.read_text

    def deny_read(self_path: Path, *args: object, **kwargs: object) -> str:
        if self_path == unreadable:
            raise PermissionError("permission denied")
        return real_read_text(self_path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", deny_read)
    with pytest.raises(RuntimeError, match="Failed to read OpenClaw config"):
        load_openclaw_config(unreadable)


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation requires platform privileges")
def test_load_openclaw_config_rejects_broken_symlink(tmp_path: Path) -> None:
    broken = tmp_path / "broken-openclaw.json"
    broken.symlink_to(tmp_path / "does-not-exist.json")
    with pytest.raises(RuntimeError, match="broken symlink"):
        load_openclaw_config(broken)


# ---------------------------------------------------------------------------
# sandbox.py regressions: sampling validation & atomic secret-safe config writes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "expected_match"),
    [
        ({"temperature": float("nan")}, "temperature must be a finite number"),
        ({"temperature": float("inf")}, "temperature must be a finite number"),
        ({"temperature": -0.1}, "temperature must be a non-negative finite number"),
        ({"temperature": True}, "temperature must be a finite number"),
        ({"seed": True}, "seed must be an integer"),
        ({"seed": False}, "seed must be an integer"),
        ({"seed": 1.5}, "seed must be an integer"),
    ],
)
def test_validate_staged_profile_rejects_invalid_sampling_params(
    tmp_path: Path, kwargs: dict[str, object], expected_match: str
) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "openclaw.json").write_text('{"agents": {"list": []}}', encoding="utf-8")

    with pytest.raises(RuntimeError, match=expected_match):
        validate_staged_openclaw_profile(staged, **kwargs)  # type: ignore[arg-type]


def test_write_config_rejects_non_finite_json_and_leaves_no_temp_files(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text('{"ok": true}', encoding="utf-8")
    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1")

    with pytest.raises(RuntimeError, match="non-JSON-compliant"):
        manager._write_config({"bad": float("nan")})

    assert config_path.read_text(encoding="utf-8") == '{"ok": true}'
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file mode and symlink checks")
def test_write_config_preserves_restrictive_mode_and_does_not_follow_symlink(tmp_path: Path) -> None:
    secret_cfg = tmp_path / "openclaw.json"
    secret_cfg.write_text('{"apiKey": "secret"}', encoding="utf-8")
    secret_cfg.chmod(0o600)
    OpenClawSandboxManager(config_path=secret_cfg, profile="prof-1")._write_config({"apiKey": "updated"})
    assert stat.S_IMODE(secret_cfg.stat().st_mode) == 0o600

    new_cfg = tmp_path / "new-openclaw.json"
    OpenClawSandboxManager(config_path=new_cfg, profile="prof-1")._write_config({"apiKey": "fresh"})
    assert stat.S_IMODE(new_cfg.stat().st_mode) == 0o600

    host_target = tmp_path / "host-openclaw.json"
    host_target.write_text('{"host": "untouched"}', encoding="utf-8")
    link_cfg = tmp_path / "profile-openclaw.json"
    link_cfg.symlink_to(host_target)
    OpenClawSandboxManager(config_path=link_cfg, profile="prof-1")._write_config({"profile": "isolated"})
    assert not link_cfg.is_symlink()
    assert json.loads(host_target.read_text(encoding="utf-8")) == {"host": "untouched"}
    assert json.loads(link_cfg.read_text(encoding="utf-8")) == {"profile": "isolated"}


# ---------------------------------------------------------------------------
# sandbox.py regressions: validate-before-mutate, plugins.deny, plugins.slots
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("agent_id", "image_name", "expected_match"),
    [
        ("", "swebench/img:latest", "Invalid OpenClaw sandbox agent_id"),
        ("   ", "swebench/img:latest", "Invalid OpenClaw sandbox agent_id"),
        ("bad:agent", "swebench/img:latest", "Invalid OpenClaw sandbox agent_id"),
        ("bad agent", "swebench/img:latest", "Invalid OpenClaw sandbox agent_id"),
        ("good-agent", "", "Invalid OpenClaw sandbox image_name"),
        ("good-agent", "img\ninjected", "Invalid OpenClaw sandbox image_name"),
    ],
)
def test_configure_rejects_invalid_spec_without_creating_workspace(
    tmp_path: Path, agent_id: str, image_name: str, expected_match: str
) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text('{"agents": {"list": []}}', encoding="utf-8")
    spec = _spec(tmp_path, agent_id=agent_id, image_name=image_name, agents_text="# guide")
    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1")

    with pytest.raises(RuntimeError, match=expected_match):
        manager.configure(spec)
    assert not spec.workspace_root.exists()


def test_configure_missing_testbed_does_not_create_workspace(tmp_path: Path) -> None:
    config_path = tmp_path / "openclaw.json"
    config_path.write_text('{"agents": {"list": []}}', encoding="utf-8")
    spec = _spec(tmp_path, create_testbed=False, agents_text="# guide")
    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1")

    with pytest.raises(RuntimeError, match="testbed bind source does not exist"):
        manager.configure(spec)
    assert not spec.workspace_root.exists()


@pytest.mark.parametrize(
    ("raw_config", "kwargs", "expected_match"),
    [
        ('{"agents": {"list": []}, "plugins": "bad"}', {}, "plugins must be an object"),
        ('{"agents": {"list": []}, "plugins": {"slots": "bad"}}', {}, "plugins.slots must be an object"),
        ('{"agents": {"list": []}, "plugins": {"deny": "bad"}}', {"headroom": True}, "plugins.deny must be an array"),
        ('{"agents": "bad"}', {"tokenless": True}, "agents must be an object"),
    ],
)
def test_configure_validates_config_before_touching_workspace_or_extensions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_config: str,
    kwargs: dict[str, object],
    expected_match: str,
) -> None:
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    config_path = profile_dir / "openclaw.json"
    config_path.write_text(raw_config, encoding="utf-8")
    spec = _spec(tmp_path, agents_text="# should never be written")

    ext_dir = _plugin_extensions_dir(tmp_path, "tokenless", "headroom")
    bin_dir = tmp_path / "tokenless-bin"
    _make_executable(bin_dir / "tokenless")
    monkeypatch.setattr(sandbox_mod, "_HOST_OPENCLAW_EXTENSIONS_DIR", ext_dir)
    monkeypatch.setattr(sandbox_mod, "_HOST_TOKENLESS_BIN_DIR", bin_dir)

    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1", **kwargs)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match=expected_match):
        manager.configure(spec)

    assert not spec.workspace_root.exists()
    assert not (profile_dir / "extensions").exists()


def test_enable_plugin_clears_inherited_deny_and_staged_rejects_bad_slots(tmp_path: Path) -> None:
    staged = tmp_path / "staged"
    staged.mkdir()
    cfg_path = staged / "openclaw.json"
    cfg_path.write_text(
        json.dumps(
            {
                "agents": {"list": [{"id": "main"}]},
                "plugins": {"allow": ["memory-core"], "deny": ["headroom", "other-plugin"]},
            }
        ),
        encoding="utf-8",
    )
    config = load_openclaw_config(cfg_path)
    sandbox_mod._enable_plugin(config, "headroom")
    assert config["plugins"]["allow"] == ["memory-core", "headroom"]
    assert config["plugins"]["deny"] == ["other-plugin"]
    assert config["plugins"]["entries"]["headroom"]["enabled"] is True

    cfg_path.write_text('{"agents": {"list": []}, "plugins": {"slots": "bad"}}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="plugins.slots must be an object"):
        validate_staged_openclaw_profile(staged, headroom=False)


# ---------------------------------------------------------------------------
# sandbox.py regressions: symlink-safe writes, binary copy, unreadable dirs, explain, stale cleanup
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation requires platform privileges")
def test_write_agents_replaces_symlink_without_clobbering_target(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("host secret\n", encoding="utf-8")
    agents_link = workspace / "AGENTS.md"
    agents_link.symlink_to(outside)

    sandbox_mod._write_agents(workspace, "# sandbox guidance")

    assert not agents_link.is_symlink()
    assert agents_link.read_text(encoding="utf-8") == "# sandbox guidance\n"
    assert outside.read_text(encoding="utf-8") == "host secret\n"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks and chmod required")
def test_inject_tokenless_binaries_handles_target_symlink_readonly_and_same_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_bin_dir = tmp_path / "host-bin"
    host_bin = _make_executable(host_bin_dir / "tokenless", "#!/bin/sh\necho new-binary\n")
    monkeypatch.setattr(sandbox_mod.shutil, "which", lambda _name: None)
    monkeypatch.setattr(sandbox_mod, "_HOST_TOKENLESS_BIN_DIR", host_bin_dir)
    monkeypatch.setattr(sandbox_mod, "_HOST_TOKENLESS_EXTRA_BIN_DIRS", ())
    monkeypatch.setattr(sandbox_mod, "_HOST_OPENCLAW_EXTENSIONS_DIR", tmp_path / "no-ext")

    workspace = tmp_path / "workspace"
    target_bin = workspace / ".runner" / "tokenless" / "bin" / "tokenless"
    target_bin.parent.mkdir(parents=True)

    protected = tmp_path / "protected-host-binary"
    protected.write_text("#!/bin/sh\necho protected\n", encoding="utf-8")
    target_bin.symlink_to(protected)
    sandbox_mod._inject_tokenless_binaries(workspace)
    assert not target_bin.is_symlink()
    assert "new-binary" in target_bin.read_text(encoding="utf-8")
    assert "protected" in protected.read_text(encoding="utf-8")

    target_bin.chmod(0o555)
    host_bin.write_text("#!/bin/sh\necho refreshed\n", encoding="utf-8")
    sandbox_mod._inject_tokenless_binaries(workspace)
    assert "refreshed" in target_bin.read_text(encoding="utf-8")

    monkeypatch.setattr(sandbox_mod.shutil, "which", lambda _name: str(target_bin))
    sandbox_mod._inject_tokenless_binaries(workspace)
    assert "refreshed" in target_bin.read_text(encoding="utf-8")


def test_resolve_host_tokenless_binary_skips_unreadable_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked_dir = tmp_path / "locked"
    locked_bin = _make_executable(locked_dir / "tokenless")
    fallback_dir = tmp_path / "fallback"
    fallback_bin = _make_executable(fallback_dir / "tokenless")
    locked_ext = tmp_path / "locked-ext"
    locked_ext.mkdir()

    real_is_file = Path.is_file
    real_iterdir = Path.iterdir
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda p: (_ for _ in ()).throw(PermissionError("EACCES")) if p == locked_bin else real_is_file(p),
    )
    monkeypatch.setattr(
        Path,
        "iterdir",
        lambda p: (_ for _ in ()).throw(PermissionError("EACCES")) if p == locked_ext else real_iterdir(p),
    )
    monkeypatch.setattr(sandbox_mod.shutil, "which", lambda _name: None)
    monkeypatch.setattr(sandbox_mod, "_HOST_TOKENLESS_BIN_DIR", locked_dir)
    monkeypatch.setattr(sandbox_mod, "_HOST_TOKENLESS_EXTRA_BIN_DIRS", (fallback_dir,))
    monkeypatch.setattr(sandbox_mod, "_HOST_OPENCLAW_EXTENSIONS_DIR", locked_ext)

    assert sandbox_mod._resolve_host_tokenless_binary("tokenless") == fallback_bin

    monkeypatch.setattr(sandbox_mod, "_HOST_TOKENLESS_EXTRA_BIN_DIRS", ())
    with pytest.raises(RuntimeError, match="Executable Tokenless binary 'tokenless' not found"):
        sandbox_mod._resolve_host_tokenless_binary("tokenless")


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation requires platform privileges")
def test_expose_plugin_extension_handles_non_dir_parent_and_cyclic_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ext_dir = _plugin_extensions_dir(tmp_path, "headroom")
    monkeypatch.setattr(sandbox_mod, "_HOST_OPENCLAW_EXTENSIONS_DIR", ext_dir)

    profile_a = tmp_path / "profile-a"
    profile_a.mkdir()
    (profile_a / "extensions").write_text("not a dir", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Cannot prepare OpenClaw extensions directory"):
        sandbox_mod._expose_plugin_extension(profile_a, "headroom", "--headroom")

    profile_b = tmp_path / "profile-b"
    ext_parent = profile_b / "extensions"
    ext_parent.mkdir(parents=True)
    loop_a, loop_b = ext_parent / "headroom", ext_parent / "loop-b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    with pytest.raises(RuntimeError, match="extension link already points elsewhere"):
        sandbox_mod._expose_plugin_extension(profile_b, "headroom", "--headroom")


def test_check_agent_config_wraps_recursion_error_and_normalizes_workspace_path(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    spec.workspace_root.mkdir(parents=True)
    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1")

    depth = sys.getrecursionlimit() + 500
    deep_json = "[" * depth + "]" * depth
    with (
        patch(
            "swe_runner.agents.openclaw.sandbox.run_command", return_value=_completed(["openclaw"], stdout=deep_json)
        ),
        pytest.raises(RuntimeError, match="returned invalid JSON"),
    ):
        manager._check_agent_config(spec)

    trailing = str(spec.workspace_root) + os.sep
    with patch(
        "swe_runner.agents.openclaw.sandbox.run_command",
        return_value=_completed(["openclaw"], stdout=json.dumps({"sandbox": {"workspaceRoot": trailing}})),
    ):
        manager._check_agent_config(spec)

    with (
        patch(
            "swe_runner.agents.openclaw.sandbox.run_command",
            return_value=_completed(["openclaw"], stdout=json.dumps({"sandbox": {"workspaceRoot": "   "}})),
        ),
        pytest.raises(RuntimeError, match="does not reference the expected workspaceRoot"),
    ):
        manager._check_agent_config(spec)


def test_remove_stale_agent_containers_skips_blank_agent_and_filters_bad_or_duplicate_ids(tmp_path: Path) -> None:
    manager = OpenClawSandboxManager(config_path=tmp_path / "openclaw.json", profile="prof-1")
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> CommandResult:
        commands.append(cmd)
        if cmd[:2] == ["docker", "ps"]:
            return _completed(cmd, stdout="cid-1\n--all\ncid-1\n  cid-2 \n-v\n")
        return _completed(cmd)

    with patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=fake_run):
        manager.remove_stale_agent_containers("   ")
        assert commands == []
        manager.remove_stale_agent_containers("case-1")
    assert ["docker", "rm", "-f", "cid-1", "cid-2"] in commands


# ---------------------------------------------------------------------------
# client.py regressions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"profile": "", "agent_id": "a1"},
        {"profile": "   ", "agent_id": "a1"},
        {"profile": "p1", "agent_id": "a\x001"},
        {"profile": "p1", "agent_id": "a1", "cli_path": "  "},
    ],
)
def test_openclaw_client_rejects_blank_or_nul_identifiers(kwargs: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="non-empty string"):
        OpenClawClient(**kwargs)


@pytest.mark.parametrize("bad_timeout", [0, -5, True, False, float("nan"), float("inf")])
def test_openclaw_client_rejects_invalid_timeout(bad_timeout: object) -> None:
    client = OpenClawClient(profile="prof-1", agent_id="agent-1")
    with pytest.raises(ValueError, match="positive finite number"):
        client.run_prompt("fix", session_id="sess-1", timeout=bad_timeout, max_steps=0)  # type: ignore[arg-type]


def test_openclaw_client_handles_bad_session_silent_nonzero_oserror_and_huge_timeout_output() -> None:
    client = OpenClawClient(profile="prof-1", agent_id="agent-1", cli_path="/tmp/bad-openclaw")
    for bad_session in ("", "   ", "sess\x001"):
        with pytest.raises(ValueError, match="session_id"):
            client.run_prompt("fix", session_id=bad_session, timeout=30, max_steps=0)

    with patch(
        "swe_runner.agents.openclaw.client.run_command",
        return_value=_completed(["openclaw"], stdout="", stderr="", returncode=137),
    ):
        outcome = client.run_prompt("fix", session_id="sess-1", timeout=30, max_steps=0)
    assert outcome.returncode == 137
    assert outcome.error == "OpenClaw local exited with return code 137"

    for err in (PermissionError("permission denied"), IsADirectoryError("is a directory")):
        with (
            patch("swe_runner.agents.openclaw.client.run_command", side_effect=err),
            pytest.raises(AgentNotFoundError, match="Failed to execute '/tmp/bad-openclaw'"),
        ):
            client.run_prompt("fix", session_id="sess-1", timeout=30, max_steps=0)

    huge_stdout = ("A" * 20000) + "TAIL_MARKER"
    timeout_exc = subprocess.TimeoutExpired(cmd=["openclaw"], timeout=90, output=huge_stdout.encode("utf-8"))
    with (
        patch("swe_runner.agents.openclaw.client.run_command", side_effect=timeout_exc),
        pytest.raises(AgentTimeoutError) as exc_info,
    ):
        client.run_prompt("fix", session_id="sess-1", timeout=30, max_steps=0)
    message = str(exc_info.value)
    assert "TAIL_MARKER" in message and "truncated" in message and len(message) < 5000


# ---------------------------------------------------------------------------
# env_checks.py regressions
# ---------------------------------------------------------------------------


def test_check_docker_available_uses_stdout_detail_and_wraps_permission_error() -> None:
    with (
        patch(
            "swe_runner.agents.env_checks.run_command",
            return_value=_completed(
                ["docker", "info"], stdout="Cannot connect to Docker daemon", stderr="", returncode=1
            ),
        ),
        pytest.raises(AgentEnvironmentError, match="Cannot connect to Docker daemon"),
    ):
        check_docker_available()

    with (
        patch("swe_runner.agents.env_checks.run_command", side_effect=PermissionError("denied")),
        pytest.raises(AgentEnvironmentError, match="Failed to execute Docker command"),
    ):
        check_docker_available()


@pytest.mark.parametrize("bad_min_gb", [float("nan"), float("inf"), -1.0, True, False])
def test_check_disk_space_rejects_invalid_threshold(bad_min_gb: object, tmp_path: Path) -> None:
    with pytest.raises(AgentEnvironmentError, match="Invalid minimum disk space threshold"):
        check_disk_space(min_gb=bad_min_gb, path=tmp_path)  # type: ignore[arg-type]


def test_check_disk_space_rejects_bad_paths_and_walks_up_to_existing_ancestor(tmp_path: Path) -> None:
    for bad_path in ("", "   ", "/tmp/bad\x00dir"):
        with pytest.raises(AgentEnvironmentError, match="non-empty and free of NUL bytes"):
            check_disk_space(min_gb=1.0, path=bad_path)

    DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
    future_output = tmp_path / "not" / "yet" / "created"
    seen_paths: list[str] = []

    def fake_disk_usage(probe: str) -> object:
        seen_paths.append(probe)
        return DiskUsage(total=100 * 1024**3, used=10 * 1024**3, free=90 * 1024**3)

    with patch("shutil.disk_usage", side_effect=fake_disk_usage):
        check_disk_space(min_gb=10.0, path=future_output)
    assert len(seen_paths) == 1 and Path(seen_paths[0]).resolve() == tmp_path.resolve()


def test_check_agent_binary_wraps_invalid_binary_and_oserror() -> None:
    register_agent_descriptor(AgentDescriptor(name="bad-bin-agent", required_binaries=("  ",)))
    try:
        with pytest.raises(AgentEnvironmentError, match="Invalid required binary name"):
            check_agent_binary("bad-bin-agent")
    finally:
        AGENT_DESCRIPTOR_REGISTRY.pop("bad-bin-agent", None)

    register_agent_descriptor(AgentDescriptor(name="oserr-bin-agent", required_binaries=("my-cli",)))
    try:
        with (
            patch("shutil.which", side_effect=OSError("bad PATH entry")),
            pytest.raises(AgentEnvironmentError, match="Failed to locate agent binary 'my-cli'"),
        ):
            check_agent_binary("oserr-bin-agent")
    finally:
        AGENT_DESCRIPTOR_REGISTRY.pop("oserr-bin-agent", None)
