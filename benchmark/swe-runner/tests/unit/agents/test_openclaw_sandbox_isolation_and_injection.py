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

"""Offline regression tests for OpenClaw sandbox isolation, validation, and binary injection."""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from swe_runner.agents.openclaw import sandbox as sandbox_mod
from swe_runner.agents.openclaw.sandbox import (
    OpenClawSandboxManager,
    OpenClawSandboxSpec,
    validate_staged_openclaw_profile,
)
from swe_runner.common.commands import CommandResult


def _completed(cmd: list[str], stdout: str = "", stderr: str = "", returncode: int = 0) -> CommandResult:
    return CommandResult(args=tuple(cmd), returncode=returncode, stdout=stdout, stderr=stderr)


def _explain_runner(workspace_root: Path) -> Callable[..., CommandResult]:
    def fake_run(cmd: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        if "explain" in cmd:
            return _completed(cmd, stdout=json.dumps({"sandbox": {"workspaceRoot": str(workspace_root)}}))
        return _completed(cmd)

    return fake_run


def _setup_host_plugins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    extensions = tmp_path / "host-extensions"
    for plugin in ("tokenless", "headroom"):
        ext_dir = extensions / plugin
        ext_dir.mkdir(parents=True, exist_ok=True)
        (ext_dir / "openclaw.plugin.json").write_text(json.dumps({"id": plugin}), encoding="utf-8")

    bin_dir = tmp_path / "host-tokenless-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    binary = bin_dir / "tokenless"
    binary.write_text("#!/bin/sh\necho tokenless-ok\n", encoding="utf-8")
    binary.chmod(0o755)

    monkeypatch.setattr(sandbox_mod, "resolve_openclaw_state_dir_from_env", lambda: None)
    monkeypatch.setattr(sandbox_mod, "_HOST_OPENCLAW_EXTENSIONS_DIR", extensions)
    monkeypatch.setattr(sandbox_mod, "_HOST_TOKENLESS_BIN_DIR", bin_dir)
    monkeypatch.setattr(sandbox_mod, "_HOST_TOKENLESS_EXTRA_BIN_DIRS", ())
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    return binary


def test_configure_deduplicates_duplicate_agent_id_entries_in_place(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    config_path = profile_dir / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "agents": {
                    "list": [
                        {"id": "main", "default": True},
                        {"id": "case-1", "customLabel": "keep-first", "sandbox": {"mode": "off"}},
                        {"id": "other-agent", "workspace": "/tmp/other"},
                        {"id": "case-1", "sandbox": {"mode": "none", "workspaceRoot": "/stale/second"}},
                        {"id": "case-1", "sandbox": {"backend": "local", "workspaceRoot": "/stale/third"}},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    testbed = tmp_path / "repo"
    testbed.mkdir()
    workspace_root = tmp_path / "openclaw-workspace"
    spec = OpenClawSandboxSpec(
        agent_id="case-1",
        image_name="swebench/case-1:latest",
        workspace_root=workspace_root,
        testbed_dir=testbed,
    )
    manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1", cli_path="openclaw")
    with patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=_explain_runner(workspace_root)):
        manager.configure(spec)

    data = json.loads(config_path.read_text(encoding="utf-8"))
    agent_list = data["agents"]["list"]
    assert [entry["id"] for entry in agent_list] == ["main", "case-1", "other-agent"]
    case_entry = agent_list[1]
    assert case_entry["customLabel"] == "keep-first"
    assert case_entry["workspace"] == str(workspace_root)
    assert case_entry["sandbox"]["mode"] == "all"
    assert case_entry["sandbox"]["backend"] == "docker"
    assert case_entry["sandbox"]["workspaceRoot"] == str(workspace_root)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX colon path and symlink checks")
def test_configure_prevalidates_testbed_colon_and_non_directory_workspace_root_before_mutations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_host_plugins(tmp_path, monkeypatch)
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    config_path = profile_dir / "openclaw.json"
    original_config = json.dumps({"agents": {"list": [{"id": "main", "default": True}]}})
    config_path.write_text(original_config, encoding="utf-8")

    # Colon in POSIX testbed_dir would corrupt Docker bind "<testbed_dir>:/testbed:rw".
    colon_testbed = tmp_path / "run:1" / "repo"
    colon_testbed.mkdir(parents=True)
    ws_for_colon = tmp_path / "ws-colon"
    manager = OpenClawSandboxManager(
        config_path=config_path,
        profile="prof-1",
        cli_path="openclaw",
        tokenless=True,
        headroom=True,
    )

    with patch("swe_runner.agents.openclaw.sandbox.run_command") as mock_run:
        with pytest.raises(RuntimeError, match="testbed_dir"):
            manager.configure(
                OpenClawSandboxSpec(
                    agent_id="case-1",
                    image_name="swebench/case-1:latest",
                    workspace_root=ws_for_colon,
                    testbed_dir=colon_testbed,
                    agents_text="# should not be written",
                )
            )
        assert not ws_for_colon.exists()
        assert not (profile_dir / "extensions").exists()
        assert config_path.read_text(encoding="utf-8") == original_config

        # Existing non-directory workspace_root (regular file, symlink to file, broken symlink).
        valid_testbed = tmp_path / "valid-repo"
        valid_testbed.mkdir()
        regular_file = tmp_path / "ws-file"
        regular_file.write_text("not a dir", encoding="utf-8")
        symlink_to_file = tmp_path / "ws-symlink-file"
        symlink_to_file.symlink_to(regular_file)
        broken_symlink = tmp_path / "ws-broken-symlink"
        broken_symlink.symlink_to(tmp_path / "missing-target")

        for bad_ws in (regular_file, symlink_to_file, broken_symlink):
            with pytest.raises((RuntimeError, ValueError)):
                manager.configure(
                    OpenClawSandboxSpec(
                        agent_id="case-1",
                        image_name="swebench/case-1:latest",
                        workspace_root=bad_ws,
                        testbed_dir=valid_testbed,
                        agents_text="# should not be written",
                    )
                )
            assert not (profile_dir / "extensions").exists()
            assert config_path.read_text(encoding="utf-8") == original_config
        mock_run.assert_not_called()

    # Windows drive-letter colon is allowed when os.name == "nt", but extra colons remain rejected.
    monkeypatch.setattr(os, "name", "nt")
    assert sandbox_mod._has_unsafe_docker_bind_colon(Path(r"C:\work\repo")) is False
    assert sandbox_mod._has_unsafe_docker_bind_colon(Path("D:/work/repo")) is False
    assert sandbox_mod._has_unsafe_docker_bind_colon(Path(r"C:\work\repo:ro")) is True
    assert sandbox_mod._has_unsafe_docker_bind_colon(Path("work:ro")) is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file permission bits")
def test_copy_binary_atomically_normalizes_umask077_and_strips_special_bits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Host umask 077 binary (0o700) must become 0o755 so non-root Docker containers can execute it.
    source_0700 = tmp_path / "src-0700"
    source_0700.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    source_0700.chmod(0o700)
    target_0700 = tmp_path / "dst" / "tokenless"
    sandbox_mod._copy_binary_atomically(source_0700, target_0700)
    assert stat.S_IMODE(target_0700.stat().st_mode) == 0o755

    # Real sticky bit (0o1700) on source must be stripped and normalized to 0o755.
    source_sticky = tmp_path / "src-sticky"
    source_sticky.write_text("#!/bin/sh\necho sticky\n", encoding="utf-8")
    source_sticky.chmod(stat.S_ISVTX | 0o700)
    target_sticky = tmp_path / "dst" / "tokenless-sticky"
    sandbox_mod._copy_binary_atomically(source_sticky, target_sticky)
    copied_mode = stat.S_IMODE(target_sticky.stat().st_mode)
    assert copied_mode == 0o755
    assert (copied_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)) == 0

    # Simulated S_ISUID | S_ISGID | S_ISVTX | 0o750 via fstat must strip all special bits -> 0o755.
    real_fstat = os.fstat

    def fake_fstat_suid(fd: int) -> object:
        st = real_fstat(fd)
        return SimpleNamespace(
            st_mode=stat.S_IFREG | stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX | 0o750,
            st_atime_ns=st.st_atime_ns,
            st_mtime_ns=st.st_mtime_ns,
        )

    target_suid = tmp_path / "dst" / "tokenless-suid"
    with monkeypatch.context() as ctx:
        ctx.setattr(os, "fstat", fake_fstat_suid)
        sandbox_mod._copy_binary_atomically(source_0700, target_suid)
    assert stat.S_IMODE(target_suid.stat().st_mode) == 0o755

    # Preserves extra group-write bit when set (0o775 -> 0o775) while stripping special bits.
    assert sandbox_mod._normalized_binary_mode(stat.S_ISGID | 0o775) == 0o775
    assert sandbox_mod._normalized_binary_mode(stat.S_ISUID | 0o700) == 0o755
    assert sandbox_mod._normalized_binary_mode(None) == 0o755

    # Fallback to 0o755 when fstat fails with OSError.
    def failing_fstat(_fd: int) -> object:
        raise OSError("fstat unavailable")

    target_fallback = tmp_path / "dst" / "tokenless-fallback"
    with monkeypatch.context() as ctx:
        ctx.setattr(os, "fstat", failing_fstat)
        sandbox_mod._copy_binary_atomically(source_0700, target_fallback)
    assert stat.S_IMODE(target_fallback.stat().st_mode) == 0o755


def test_tokenless_binary_record_guards_stat_and_is_symlink_against_toctou_oserror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source-tokenless"
    target = tmp_path / "target-tokenless"
    source.write_text("#!/bin/sh\necho src\n", encoding="utf-8")
    target.write_text("#!/bin/sh\necho dst\n", encoding="utf-8")

    # Baseline valid record works as expected.
    ok_record = sandbox_mod._tokenless_binary_record("tokenless", source, target)
    assert ok_record["copied_exists"] is True
    assert ok_record["copied_size"] == len("#!/bin/sh\necho dst\n")
    assert ok_record["source_is_symlink"] is False
    assert ok_record["copied_is_symlink"] is False

    # TOCTOU: _safe_is_file returns True, then target.stat() raises FileNotFoundError.
    real_stat = Path.stat

    def failing_target_stat(self_path: Path, *args: object, **kwargs: object) -> os.stat_result:
        if self_path == target:
            raise FileNotFoundError("vanished during TOCTOU")
        return real_stat(self_path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(sandbox_mod, "_safe_is_file", lambda _p: True)
    monkeypatch.setattr(Path, "stat", failing_target_stat)
    stat_record = sandbox_mod._tokenless_binary_record("tokenless", source, target)
    assert stat_record["copied_size"] is None
    assert stat_record["copied_exists"] is False

    # is_symlink raising PermissionError on both source and target must not crash.
    monkeypatch.setattr(Path, "is_symlink", lambda _self: (_ for _ in ()).throw(PermissionError("EACCES")))
    symlink_record = sandbox_mod._tokenless_binary_record("tokenless", source, target)
    assert symlink_record["source_is_symlink"] is False
    assert symlink_record["copied_is_symlink"] is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions and symlinks")
def test_configure_non_tokenless_cleans_stale_tokenless_artifacts_across_arms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_host_plugins(tmp_path, monkeypatch)
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    config_path = profile_dir / "openclaw.json"
    config_path.write_text('{"agents": {"list": [{"id": "main", "default": true}]}}', encoding="utf-8")

    testbed = tmp_path / "repo"
    testbed.mkdir()
    workspace_root = tmp_path / "reused-workspace"
    spec = OpenClawSandboxSpec("case-1", "swebench/case-1:latest", workspace_root, testbed)

    # Run 1: tokenless arm injects .runner/tokenless/bin/tokenless and injection.json.
    with patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=_explain_runner(workspace_root)):
        OpenClawSandboxManager(config_path=config_path, profile="prof-1", tokenless=True).configure(spec)

    tokenless_dir = workspace_root / ".runner" / "tokenless"
    assert (tokenless_dir / "bin" / "tokenless").is_file()
    assert (tokenless_dir / "injection.json").is_file()
    keep_runner_file = workspace_root / ".runner" / "keep.txt"
    keep_runner_file.write_text("keep-me", encoding="utf-8")
    keep_ws_file = workspace_root / "notes.txt"
    keep_ws_file.write_text("workspace-note", encoding="utf-8")

    # Run 2: baseline arm (tokenless=False) removes stale .runner/tokenless cleanly.
    with patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=_explain_runner(workspace_root)):
        OpenClawSandboxManager(config_path=config_path, profile="prof-1", tokenless=False).configure(spec)

    assert not os.path.lexists(tokenless_dir)
    assert keep_runner_file.read_text(encoding="utf-8") == "keep-me"
    assert keep_ws_file.read_text(encoding="utf-8") == "workspace-note"

    # Run 3: tokenless arm again, then make .runner/tokenless/bin read-only (0o555), then switch to headroom arm.
    with patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=_explain_runner(workspace_root)):
        OpenClawSandboxManager(config_path=config_path, profile="prof-1", tokenless=True).configure(spec)
    (tokenless_dir / "bin" / "tokenless").chmod(0o555)
    (tokenless_dir / "bin").chmod(0o555)

    with patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=_explain_runner(workspace_root)):
        OpenClawSandboxManager(config_path=config_path, profile="prof-1", tokenless=False, headroom=True).configure(
            spec
        )

    assert not os.path.lexists(tokenless_dir)
    assert keep_runner_file.read_text(encoding="utf-8") == "keep-me"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink checks")
def test_stale_tokenless_cleanup_never_follows_symlinks_and_handles_regular_file(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    config_path = profile_dir / "openclaw.json"
    config_path.write_text('{"agents": {"list": [{"id": "main", "default": true}]}}', encoding="utf-8")
    testbed = tmp_path / "repo"
    testbed.mkdir()

    def _run_baseline(ws: Path) -> None:
        spec = OpenClawSandboxSpec("case-1", "swebench/case-1:latest", ws, testbed)
        manager = OpenClawSandboxManager(config_path=config_path, profile="prof-1", tokenless=False)
        with patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=_explain_runner(ws)):
            manager.configure(spec)

    # Case A: .runner/tokenless is a symlink to an external directory -> unlink symlink only.
    ext_dir = tmp_path / "external-dir"
    ext_dir.mkdir()
    ext_secret = ext_dir / "secret.txt"
    ext_secret.write_text("do-not-delete", encoding="utf-8")
    ws_a = tmp_path / "ws-a"
    (ws_a / ".runner").mkdir(parents=True)
    (ws_a / ".runner" / "tokenless").symlink_to(ext_dir)
    _run_baseline(ws_a)
    assert not os.path.lexists(ws_a / ".runner" / "tokenless")
    assert ext_secret.read_text(encoding="utf-8") == "do-not-delete"

    # Case B: .runner/tokenless is a broken symlink -> unlink symlink cleanly.
    ws_b = tmp_path / "ws-b"
    (ws_b / ".runner").mkdir(parents=True)
    (ws_b / ".runner" / "tokenless").symlink_to(tmp_path / "nonexistent-target")
    _run_baseline(ws_b)
    assert not os.path.lexists(ws_b / ".runner" / "tokenless")

    # Case C: .runner/tokenless is a regular file -> unlink file cleanly.
    ws_c = tmp_path / "ws-c"
    (ws_c / ".runner").mkdir(parents=True)
    (ws_c / ".runner" / "tokenless").write_text("stale-file", encoding="utf-8")
    _run_baseline(ws_c)
    assert not os.path.lexists(ws_c / ".runner" / "tokenless")

    # Case D: .runner/tokenless is a real directory containing symlinks to external file/dir.
    ext_file = tmp_path / "external-file.txt"
    ext_file.write_text("protected-file", encoding="utf-8")
    ws_d = tmp_path / "ws-d"
    (ws_d / ".runner" / "tokenless").mkdir(parents=True)
    (ws_d / ".runner" / "tokenless" / "bin").symlink_to(ext_dir)
    (ws_d / ".runner" / "tokenless" / "link").symlink_to(ext_file)
    _run_baseline(ws_d)
    assert not os.path.lexists(ws_d / ".runner" / "tokenless")
    assert ext_secret.read_text(encoding="utf-8") == "do-not-delete"
    assert ext_file.read_text(encoding="utf-8") == "protected-file"

    # Case E: .runner itself is a symlink to an external directory with tokenless/ inside -> do not follow.
    ext_runner = tmp_path / "external-runner"
    (ext_runner / "tokenless").mkdir(parents=True)
    ext_runner_file = ext_runner / "tokenless" / "keep.txt"
    ext_runner_file.write_text("never-follow-runner-symlink", encoding="utf-8")
    ws_e = tmp_path / "ws-e"
    ws_e.mkdir()
    (ws_e / ".runner").symlink_to(ext_runner)
    _run_baseline(ws_e)
    assert ext_runner_file.read_text(encoding="utf-8") == "never-follow-runner-symlink"


def test_load_path_plugin_id_resolves_entry_files_direct_manifests_and_json5(tmp_path: Path) -> None:
    # 1. Entry file pointing to index.js beside JSON5 openclaw.plugin.json (comments + trailing comma).
    tl_dir = tmp_path / "custom-checkout-tl"
    tl_dir.mkdir()
    tl_manifest = tl_dir / "openclaw.plugin.json"
    tl_manifest.write_text(
        "\ufeff// line comment\n"
        "{\n"
        "  /* block comment */\n"
        '  id: "tokenless",\n'
        "  version: '1.0.0',\n"
        "}\n",
        encoding="utf-8",
    )
    tl_entry = tl_dir / "index.js"
    tl_entry.write_text("export default {};\n", encoding="utf-8")

    assert sandbox_mod._load_path_plugin_id(str(tl_dir)) == "tokenless"
    assert sandbox_mod._load_path_plugin_id(str(tl_entry)) == "tokenless"
    assert sandbox_mod._load_path_plugin_id(str(tl_manifest)) == "tokenless"

    # 2. Direct openclaw.plugin.json manifest for headroom (standard JSON + trailing comment via JSON5).
    hr_dir = tmp_path / "custom-checkout-hr"
    hr_dir.mkdir()
    hr_manifest = hr_dir / "openclaw.plugin.json"
    hr_manifest.write_text('{\n  "id": "headroom", // inline comment\n}\n', encoding="utf-8")
    hr_entry = hr_dir / "main.mjs"
    hr_entry.write_text("export default {};\n", encoding="utf-8")

    assert sandbox_mod._load_path_plugin_id(str(hr_manifest)) == "headroom"
    assert sandbox_mod._load_path_plugin_id(str(hr_entry)) == "headroom"

    # 3. Symlinked entry file pointing into plugin checkout (POSIX).
    if sys.platform != "win32":
        link_entry = tmp_path / "linked-entry.js"
        link_entry.symlink_to(tl_entry)
        assert sandbox_mod._load_path_plugin_id(str(link_entry)) == "tokenless"

    # 4. Unrelated entry file with corrupt or missing manifest preserves path.stem fallback.
    corrupt_dir = tmp_path / "corrupt-plugin"
    corrupt_dir.mkdir()
    (corrupt_dir / "openclaw.plugin.json").write_text("{not valid json5", encoding="utf-8")
    corrupt_entry = corrupt_dir / "helper.js"
    corrupt_entry.write_text("export default {};\n", encoding="utf-8")
    assert sandbox_mod._load_path_plugin_id(str(corrupt_entry)) == "helper"
    assert sandbox_mod._load_path_plugin_id(str(corrupt_dir)) == "corrupt-plugin"
    assert sandbox_mod._load_path_plugin_id(str(tmp_path / "missing" / "standalone.js")) == "standalone"


def test_arm_isolation_strips_entry_file_manifest_and_json5_load_paths_and_keeps_guardrails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_host_plugins(tmp_path, monkeypatch)

    tl_dir = tmp_path / "vendor-tl"
    tl_dir.mkdir()
    (tl_dir / "openclaw.plugin.json").write_text("// tokenless\n{ id: 'tokenless', }\n", encoding="utf-8")
    tl_entry = tl_dir / "index.js"
    tl_entry.write_text("export default {};\n", encoding="utf-8")

    hr_dir = tmp_path / "vendor-hr"
    hr_dir.mkdir()
    hr_manifest = hr_dir / "openclaw.plugin.json"
    hr_manifest.write_text("/* headroom */\n{ \"id\": \"headroom\", }\n", encoding="utf-8")
    hr_entry = hr_dir / "index.js"
    hr_entry.write_text("export default {};\n", encoding="utf-8")

    keep_dir = tmp_path / "vendor-memory"
    keep_dir.mkdir()
    (keep_dir / "openclaw.plugin.json").write_text('{"id": "memory-core"}', encoding="utf-8")
    keep_entry = keep_dir / "index.js"
    keep_entry.write_text("export default {};\n", encoding="utf-8")

    all_paths = [str(keep_entry), str(tl_dir), str(tl_entry), str(hr_manifest), str(hr_entry)]
    base_cfg = {"agents": {"list": []}, "plugins": {"load": {"paths": all_paths}}}
    testbed = tmp_path / "repo"
    testbed.mkdir()

    for arm_name, tokenless, headroom, expected_paths, expected_deny in (
        ("baseline", False, False, [str(keep_entry)], ["tokenless", "headroom"]),
        ("tokenless", True, False, [str(keep_entry), str(tl_dir), str(tl_entry)], ["headroom"]),
        ("headroom", False, True, [str(keep_entry), str(hr_manifest), str(hr_entry)], ["tokenless"]),
    ):
        profile_dir = tmp_path / f"profile-{arm_name}"
        profile_dir.mkdir()
        config_path = profile_dir / "openclaw.json"
        config_path.write_text(json.dumps(base_cfg), encoding="utf-8")
        ws = tmp_path / f"ws-{arm_name}"
        spec = OpenClawSandboxSpec("case-1", "swebench/case-1:latest", ws, testbed)

        validate_staged_openclaw_profile(profile_dir, tokenless=tokenless, headroom=headroom)
        manager = OpenClawSandboxManager(
            config_path=config_path,
            profile=f"prof-{arm_name}",
            tokenless=tokenless,
            headroom=headroom,
        )
        with patch("swe_runner.agents.openclaw.sandbox.run_command", side_effect=_explain_runner(ws)):
            manager.configure(spec)

        plugins = json.loads(config_path.read_text(encoding="utf-8"))["plugins"]
        assert plugins["load"]["paths"] == expected_paths
        assert plugins["deny"] == expected_deny

    # Compatibility guardrails: plugins=None and plugins.deny=None stay rejected.
    bad_dir = tmp_path / "profile-bad"
    bad_dir.mkdir()
    for bad_plugins in (None, {"deny": None}):
        (bad_dir / "openclaw.json").write_text(json.dumps({"plugins": bad_plugins}), encoding="utf-8")
        with pytest.raises(RuntimeError, match=r"^Invalid OpenClaw config: plugins"):
            validate_staged_openclaw_profile(bad_dir)
