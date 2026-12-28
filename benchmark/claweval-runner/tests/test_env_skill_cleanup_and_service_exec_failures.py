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

"""Regression tests for OpenClaw env cleanup, skill cleanup, and _service_exec."""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import stat
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK_ENV_SCRIPT = REPO_ROOT / "scripts" / "check_openclaw_env.py"


def _load_check_env(monkeypatch: pytest.MonkeyPatch, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, CHECK_ENV_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)
    spec.loader.exec_module(mod)
    return mod


def _stub_proc_and_docker(mod: ModuleType) -> ExitStack:
    stack = ExitStack()
    for attr in ("_fix_processes", "_fix_docker_containers", "check_processes", "check_docker_containers"):
        stack.enter_context(patch.object(mod, attr, return_value=[]))
    return stack


class TestCheckOpenclawEnvFailures:
    def test_resolve_config_path_ignores_blank_and_preserves_nonblank_whitespace(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        env_cfg = tmp_path / "env.json"
        monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
        mod = _load_check_env(monkeypatch, "ce_check_env_ws")
        assert mod.resolve_openclaw_config_path("   ") == env_cfg
        spaced = f"  {tmp_path / 'custom.json'}  "
        assert mod.resolve_openclaw_config_path(spaced) == Path(spaced)
        trailing = tmp_path / "state " / "openclaw.json"
        assert mod.resolve_openclaw_config_path(str(trailing)) == trailing
        monkeypatch.setenv("OPENCLAW_CONFIG", str(trailing))
        assert mod.resolve_openclaw_config_path("   ") == trailing

        # CLI main() also treats whitespace-only --config as blank while keeping
        # leading/trailing whitespace in nonblank --config arguments intact.
        seen_configs: list[object] = []
        with patch.object(sys, "argv", [str(CHECK_ENV_SCRIPT), "--config", str(trailing)]), \
             patch.object(mod, "check_config", side_effect=lambda c=None: seen_configs.append(c) or []), \
             patch.object(mod, "check_filesystem", return_value=[]), \
             patch.object(mod, "check_processes", return_value=[]), \
             patch.object(mod, "check_docker_containers", return_value=[]), \
             pytest.raises(SystemExit) as exc:
            mod.main()
        assert exc.value.code == 0
        assert seen_configs == [str(trailing)]

    @pytest.mark.parametrize(("raw_bytes", "expected"), [
        (b"{bad json", "invalid JSON"),
        (b"\xff\xfe\xfd", "not valid UTF-8"),
        (b"[]", "must be a JSON object"),
        (b"null", "must be a JSON object"),
        (b'{"agents": null, "mcp": null, "tools": null}', None),
        (b'{"agents": "bad", "mcp": [], "tools": 123}', "invalid config section"),
        (b'{"agents": {"list": "bad"}, "mcp": {"servers": []}}', "invalid config section"),
    ])
    def test_check_config_handles_malformed_json_and_section_types(
        self, tmp_path: Path, monkeypatch, raw_bytes: bytes, expected: str | None
    ) -> None:
        mod = _load_check_env(monkeypatch, "ce_check_env_badcfg")
        cfg = tmp_path / "openclaw.json"
        cfg.write_bytes(raw_bytes)
        issues = mod.check_config(cfg)
        assert issues == [] if expected is None else any(expected in msg for msg in issues)

    def test_check_config_reports_directory_and_broken_symlink(self, tmp_path: Path, monkeypatch) -> None:
        mod = _load_check_env(monkeypatch, "ce_check_env_dir_link")
        cfg_dir = tmp_path / "dir_as_config"
        cfg_dir.mkdir()
        assert any("directory" in msg for msg in mod.check_config(cfg_dir))
        if not hasattr(os, "symlink"):
            pytest.skip("symlinks unavailable")
        broken = tmp_path / "broken.json"
        try:
            broken.symlink_to(tmp_path / "does-not-exist.json")
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
        assert any("broken" in msg for msg in mod.check_config(broken))

    def test_fix_section_helpers_tolerate_null_and_wrong_types(self, monkeypatch) -> None:
        mod = _load_check_env(monkeypatch, "ce_check_env_null_sections")
        for bad in (
            {"agents": None, "mcp": None, "tools": None},
            {"agents": [], "mcp": "bad", "tools": []},
            {"agents": {"list": None}, "mcp": {"servers": None}},
            {"agents": {"list": "bad"}, "mcp": {"servers": ["ce-mock-1"]}},
        ):
            assert mod._fix_agents(bad) == [] and mod._fix_mcp_servers(bad) == [] and mod._fix_tools(bad) == []

    def test_atomic_write_config_rejects_invalid_inputs_and_preserves_target(self, tmp_path: Path, monkeypatch) -> None:
        mod = _load_check_env(monkeypatch, "ce_check_env_atomic_invalid")
        cfg = tmp_path / "openclaw.json"
        cfg.write_text('{"keep": 1}\n', encoding="utf-8")
        with pytest.raises(ValueError, match="JSON object"):
            mod.atomic_write_config(cfg, ["not", "a", "dict"])  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            mod.atomic_write_config(cfg, {"bad": float("nan")})
        with pytest.raises(ValueError, match="empty"):
            mod.atomic_write_config("   ", {"ok": True})
        cfg_dir = tmp_path / "subdir"
        cfg_dir.mkdir()
        with pytest.raises(IsADirectoryError):
            mod.atomic_write_config(cfg_dir, {"ok": True})
        assert json.loads(cfg.read_text(encoding="utf-8")) == {"keep": 1}
        assert list(tmp_path.glob(".openclaw-cfg-*")) == []

    def test_fix_env_cleans_filesystem_when_config_corrupt_or_unwritable(self, tmp_path: Path, monkeypatch) -> None:
        mod = _load_check_env(monkeypatch, "ce_check_env_corrupt_fix")
        cfg = tmp_path / "openclaw.json"
        cfg.write_text("{truncated", encoding="utf-8")
        ws = tmp_path / "workspace-claweval-t1"
        ws.mkdir()
        with _stub_proc_and_docker(mod):
            assert mod.fix_env(cfg) is False
        assert not ws.exists() and cfg.read_text(encoding="utf-8") == "{truncated"
        cfg.write_text('{"agents": {"list": [{"id": "claweval-t2"}]}}\n', encoding="utf-8")
        ws2 = tmp_path / "workspace-claweval-t2"
        ws2.mkdir()
        with _stub_proc_and_docker(mod), patch.object(mod, "atomic_write_config", side_effect=PermissionError("ro")):
            assert mod.fix_env(cfg) is False
        assert not ws2.exists()

    def test_scan_and_check_processes_handles_errors_and_paths(self, monkeypatch) -> None:
        mod = _load_check_env(monkeypatch, "ce_check_env_procs")
        with patch.object(mod.subprocess, "run", side_effect=FileNotFoundError):
            assert mod.check_processes() == []
        for side_effect, expected in (
            (subprocess.TimeoutExpired("ps", 10), "timed out"),
            (PermissionError("denied"), "failed to inspect"),
        ):
            with patch.object(mod.subprocess, "run", side_effect=side_effect):
                assert any(expected in msg for msg in mod.check_processes())
        with patch.object(mod.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="err")):
            assert any("exited with status 1" in msg for msg in mod.check_processes())
        ok_res = SimpleNamespace(
            returncode=0,
            stdout="  PID COMMAND\n 2222 python mock_services/web-real/server.py --label 中文\n 3333 python mock_services\\contacts\\server.py\n 4444 grep mock_services/contacts/server.py\n",
            stderr="",
        )
        with patch.object(mod.subprocess, "run", return_value=ok_res) as mock_run:
            found = mod._find_mock_processes()
        assert [pid for pid, _ in found] == [2222, 3333]
        assert mock_run.call_args.kwargs["encoding"] == "utf-8" and mock_run.call_args.kwargs["errors"] == "replace"

    def test_fix_processes_avoids_pid_substring_collision_and_stray_sigkill(self, monkeypatch) -> None:
        mod = _load_check_env(monkeypatch, "ce_check_env_pid_collision")
        scans = [
            [(123, "python mock_services/a/server.py"), (12345, "python mock_services/b/server.py")],
            [(12345, "python mock_services/b/server.py"), (99999, "python mock_services/c/server.py")],
            [(99999, "python mock_services/c/server.py")],
        ]
        killed_calls: list[tuple[int, int]] = []
        with patch.object(mod, "_find_mock_processes", side_effect=scans), patch.object(
            mod.os, "kill", side_effect=lambda p, s: killed_calls.append((p, s))
        ), patch.object(mod.time, "sleep"):
            actions = mod._fix_processes()
        assert any("terminated pid=123:" in a for a in actions) and any("killed pid=12345:" in a for a in actions)
        assert all(pid != 99999 for pid, _ in killed_calls)

    def test_docker_cleanup_deduplicates_and_rejects_flag_like_ids(self, monkeypatch) -> None:
        mod = _load_check_env(monkeypatch, "ce_check_env_docker")
        with patch.object(mod.subprocess, "run", side_effect=PermissionError("no exec")):
            assert any("failed" in msg for msg in mod.check_docker_containers())
        ls_res = SimpleNamespace(returncode=0, stdout="abc123\n-v\nabc123\ndef456\n", stderr="")
        rm_res = SimpleNamespace(returncode=0, stdout="", stderr="")
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append(cmd)
            assert kwargs["encoding"] == "utf-8" and kwargs["errors"] == "replace"
            return ls_res if cmd[1] == "container" else rm_res

        with patch.object(mod.subprocess, "run", side_effect=fake_run):
            removed = mod._fix_docker_containers()
        assert removed == ["removed container abc123", "removed container def456"]
        assert seen_cmds[1:] == [["docker", "rm", "-f", "--", "abc123"], ["docker", "rm", "-f", "--", "def456"]]

    def test_filesystem_cleanup_handles_readonly_files_symlinks_and_preserves_mcporter_dirs(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = _load_check_env(monkeypatch, "ce_check_env_fs")
        ro_ws, ro_sub = tmp_path / "workspace-claweval-ro", tmp_path / "workspace-claweval-ro" / "sub"
        ro_sub.mkdir(parents=True)
        ro_file = ro_sub / "locked.txt"
        ro_file.write_text("x", encoding="utf-8")
        ro_file.chmod(0o444)
        if os.name != "nt":
            ro_sub.chmod(0o555)
        (tmp_path / "agents").mkdir()
        (tmp_path / "agents" / "claweval-file").write_text("stray", encoding="utf-8")
        mcporter_dir = tmp_path / "mcporter"
        mcporter_real_dir = mcporter_dir / "claw-eval-dir.json"
        mcporter_real_dir.mkdir(parents=True)
        mcporter_keep = mcporter_real_dir / "keep.txt"
        mcporter_keep.write_text("preserve dir contents", encoding="utf-8")
        mcporter_file = mcporter_dir / "claw-eval-file.json"
        mcporter_file.write_text("{}", encoding="utf-8")
        mcporter_file.chmod(0o444)
        external_dir = tmp_path / "external_user_dir"
        external_dir.mkdir()
        external_secret = external_dir / "keep.txt"
        external_secret.write_text("do not delete", encoding="utf-8")
        symlink_created = False
        mcporter_link = mcporter_dir / "claw-eval-link.json"
        if hasattr(os, "symlink"):
            try:
                (tmp_path / "workspace-claweval-link").symlink_to(external_dir, target_is_directory=True)
                mcporter_link.symlink_to(external_dir, target_is_directory=True)
                symlink_created = True
            except OSError:
                pass
        removed = mod._fix_filesystem(tmp_path / "openclaw.json")
        assert not ro_ws.exists()
        assert not (tmp_path / "agents" / "claweval-file").exists()
        assert not mcporter_file.exists()
        assert mcporter_real_dir.is_dir()
        assert mcporter_keep.read_text(encoding="utf-8") == "preserve dir contents"
        assert not any("claw-eval-dir.json" in entry for entry in removed)
        if symlink_created:
            assert not (tmp_path / "workspace-claweval-link").exists()
            assert not mcporter_link.exists() and not mcporter_link.is_symlink()
            assert external_secret.read_text(encoding="utf-8") == "do not delete"

    def test_handle_readonly_remove_preserves_traversal_permission_error(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = _load_check_env(monkeypatch, "ce_check_env_rmtree_traversal")
        blocked_ws = tmp_path / "workspace-claweval-01-blocked"
        blocked_sub = blocked_ws / "locked"
        blocked_sub.mkdir(parents=True)
        later_ws = tmp_path / "workspace-claweval-02-later"
        later_ws.mkdir()

        # Direct callback check: os.open/os.scandir must preserve PermissionError (not TypeError).
        with pytest.raises(PermissionError, match="open denied"):
            mod._handle_readonly_remove(os.open, str(blocked_sub), PermissionError("open denied"))
        with pytest.raises(PermissionError, match="scandir denied"):
            mod._handle_readonly_remove(os.scandir, str(blocked_sub), PermissionError("scandir denied"))

        # End-to-end cleanup check: traversal PermissionError must not abort subsequent
        # artifact cleanup or the final recheck in fix_env().
        cfg = tmp_path / "openclaw.json"
        cfg.write_text("{}\n", encoding="utf-8")
        if os.name != "nt" and (not hasattr(os, "geteuid") or os.geteuid() != 0):
            blocked_sub.chmod(0o000)
            try:
                with _stub_proc_and_docker(mod):
                    assert mod.fix_env(cfg) is False
                assert blocked_ws.exists()
                assert not later_ws.exists()
            finally:
                blocked_sub.chmod(stat.S_IRWXU)
        else:
            real_rmtree = mod.shutil.rmtree

            def fake_rmtree(path, *args, **kwargs):
                if Path(path) == blocked_ws:
                    cb = kwargs.get("onexc")
                    if cb is not None:
                        cb(os.open, str(blocked_sub), PermissionError("open denied"))
                    else:
                        err = PermissionError("open denied")
                        kwargs["onerror"](os.open, str(blocked_sub), (PermissionError, err, None))
                    return
                real_rmtree(path, *args, **kwargs)

            with _stub_proc_and_docker(mod), patch.object(mod.shutil, "rmtree", side_effect=fake_rmtree):
                assert mod.fix_env(cfg) is False
            assert blocked_ws.exists()
            assert not later_ws.exists()

    def test_check_filesystem_reports_unreadable_directory(self, tmp_path: Path, monkeypatch) -> None:
        mod = _load_check_env(monkeypatch, "ce_check_env_perm")
        agents_dir = tmp_path / "agents"
        agents_dir.mkdir()
        if os.name != "nt" and (not hasattr(os, "geteuid") or os.geteuid() != 0):
            agents_dir.chmod(0o000)
            try:
                assert any("cannot inspect" in msg for msg in mod.check_filesystem(tmp_path / "openclaw.json"))
            finally:
                agents_dir.chmod(stat.S_IRWXU)
        else:
            orig_iterdir = Path.iterdir
            def guarded(self: Path):
                if self == agents_dir:
                    raise PermissionError("denied")
                return orig_iterdir(self)
            with patch.object(Path, "iterdir", guarded):
                assert any("cannot inspect" in msg for msg in mod.check_filesystem(tmp_path / "openclaw.json"))

    def test_cli_does_not_crash_under_ascii_locale(self, tmp_path: Path) -> None:
        cfg = tmp_path / "openclaw.json"
        env = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONIOENCODING": "ascii"}
        env.pop("PYTHONUTF8", None)
        res = subprocess.run(
            [sys.executable, str(CHECK_ENV_SCRIPT), "--config", str(cfg)],
            capture_output=True, text=True, encoding="ascii", errors="replace", env=env, timeout=15, check=False,
        )
        assert "UnicodeEncodeError" not in res.stderr
        assert res.returncode in {0, 1}


class TestSkillGeneratorFailures:
    def test_resolve_openclaw_dir_ignores_blank_and_preserves_nonblank_whitespace(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from ce_runner import skill_generator

        env_cfg = tmp_path / "env_state" / "openclaw.json"
        monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
        assert skill_generator.resolve_openclaw_dir(openclaw_dir="   ", config_path="   ") == env_cfg.parent
        spaced_dir = tmp_path / "state "
        assert skill_generator.resolve_openclaw_dir(openclaw_dir=str(spaced_dir)) == spaced_dir
        spaced_cfg = tmp_path / "cfg_state " / "openclaw.json"
        assert skill_generator.resolve_openclaw_dir(config_path=str(spaced_cfg)) == spaced_cfg.parent

    @pytest.mark.parametrize("bad_id", ["", "   ", ".", "..", "../escape", "a/b", "a\\b", "bad\x00id"])
    def test_cleanup_task_skill_skips_unsafe_task_ids_without_raising_or_deleting(
        self, tmp_path: Path, bad_id: str
    ) -> None:
        from ce_runner.skill_generator import cleanup_task_skill

        state_dir = tmp_path / "state"
        (state_dir / "mcporter").mkdir(parents=True)
        outside = tmp_path / "escape.json"
        outside.write_text("keep", encoding="utf-8")
        # Must be a safe best-effort no-op (no exception, no external deletion).
        cleanup_task_skill(bad_id, openclaw_dir=state_dir)
        assert outside.read_text(encoding="utf-8") == "keep"

    def test_infra_cleanup_continues_after_unsafe_task_id(self, tmp_path: Path) -> None:
        from ce_runner import infra

        state_dir = tmp_path / "state"
        (state_dir / "mcporter").mkdir(parents=True)
        (state_dir / "mcporter" / "claw-eval-t001.json").write_text("{}", encoding="utf-8")
        valid_agent_dir = state_dir / "agents" / "claweval-t001"
        valid_ws_dir = state_dir / "workspace-claweval-t001"
        valid_agent_dir.mkdir(parents=True)
        valid_ws_dir.mkdir(parents=True)
        (valid_ws_dir / "TOOLS.md").write_text("# tools", encoding="utf-8")
        outside = tmp_path / "escape.json"
        outside.write_text("keep", encoding="utf-8")
        cfg = state_dir / "openclaw.json"
        cfg.write_text(
            json.dumps(
                {
                    "agents": {
                        "list": [
                            {"id": "claweval-../escape"},
                            {"id": "claweval-t001"},
                        ]
                    },
                    "mcp": {"servers": {}},
                    "tools": {"profile": "minimal"},
                }
            ),
            encoding="utf-8",
        )

        infra.cleanup_config(config_path=str(cfg))

        assert outside.read_text(encoding="utf-8") == "keep"
        assert not (state_dir / "mcporter" / "claw-eval-t001.json").exists()
        assert not valid_agent_dir.exists()
        assert not valid_ws_dir.exists()

    def test_cleanup_task_skill_handles_broken_symlinks_dirs_and_workspace_symlink(self, tmp_path: Path) -> None:
        from ce_runner.skill_generator import cleanup_task_skill

        state_dir = tmp_path / "state"
        mcporter_dir = state_dir / "mcporter"
        mcporter_dir.mkdir(parents=True)
        ws_dir = state_dir / "workspace-claweval-tdir"
        (ws_dir / "TOOLS.md").mkdir(parents=True)
        cleanup_task_skill("tdir", openclaw_dir=state_dir)
        assert (ws_dir / "TOOLS.md").is_dir()

        if not hasattr(os, "symlink"):
            pytest.skip("symlinks unavailable")
        broken_mcporter = mcporter_dir / "claw-eval-tlink.json"
        ext_dir = tmp_path / "external_ws"
        ext_dir.mkdir()
        ext_tools = ext_dir / "TOOLS.md"
        ext_tools.write_text("keep", encoding="utf-8")
        try:
            broken_mcporter.symlink_to(tmp_path / "missing.json")
            (state_dir / "workspace-claweval-tlink").symlink_to(ext_dir, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
        cleanup_task_skill("tlink", openclaw_dir=state_dir)
        assert not broken_mcporter.is_symlink()
        assert ext_tools.read_text(encoding="utf-8") == "keep"

    def test_skill_generator_and_infra_guard_home_tilde_and_control_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ce_runner import infra, skill_generator

        fake_home, work_dir = tmp_path / "fake_home", tmp_path / "work"
        (fake_home / "mcporter").mkdir(parents=True)
        (work_dir / "~" / "mcporter").mkdir(parents=True)
        home_marker = fake_home / "mcporter" / "claw-eval-t001.json"
        local_marker = work_dir / "~" / "mcporter" / "claw-eval-t001.json"
        home_marker.write_text("keep-home", encoding="utf-8")
        local_marker.write_text("remove-local", encoding="utf-8")
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("USERPROFILE", str(fake_home))
        monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
        monkeypatch.chdir(work_dir)

        assert skill_generator.resolve_openclaw_dir(openclaw_dir="./~/state") == work_dir / "~" / "state"
        assert infra._resolve_config_path("./~/openclaw.json") == str(work_dir / "~" / "openclaw.json")
        monkeypatch.setattr(skill_generator, "_MCPORTER_DIR", "./~/mcporter")
        monkeypatch.setattr(skill_generator, "_OPENCLAW_DIR", str(work_dir / "state"))
        skill_generator.cleanup_task_skill("T001")
        assert home_marker.read_text(encoding="utf-8") == "keep-home" and not local_marker.exists()

        # Anchored ./~/openclaw.json in restart_gateway updates cwd copy, never $HOME.
        home_cfg, local_cfg = fake_home / "openclaw.json", work_dir / "~" / "openclaw.json"
        home_cfg.write_text('{"gateway":{"port":18789}}', encoding="utf-8")
        local_cfg.write_text('{"gateway":{"port":18789}}', encoding="utf-8")
        with (
            patch.object(infra, "_gateway_env", return_value={}),
            patch.object(infra, "_check_user_bus"),
            patch.object(infra.subprocess, "run", return_value=SimpleNamespace(returncode=0)),
            patch.object(infra.httpx, "get", return_value=SimpleNamespace(status_code=200)),
            patch.object(infra.time, "sleep"),
        ):
            assert infra.restart_gateway("./~/openclaw.json", 18789) is True
        assert json.loads(home_cfg.read_text(encoding="utf-8")) == {"gateway": {"port": 18789}}
        assert json.loads(local_cfg.read_text(encoding="utf-8"))["gateway"]["mode"] == "local"

        for key in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
            monkeypatch.setenv(key, "   ")
        spec = importlib.util.spec_from_file_location("ce_sg_no_home", REPO_ROOT / "src/ce_runner/skill_generator.py")
        assert spec and spec.loader
        no_home_sg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(no_home_sg)
        assert no_home_sg._DEFAULT_OPENCLAW_DIR is None
        monkeypatch.setattr(skill_generator, "_OPENCLAW_DIR", skill_generator._DEFAULT_OPENCLAW_DIR)
        for fn in (
            skill_generator.resolve_openclaw_dir,
            lambda: skill_generator.resolve_openclaw_dir(openclaw_dir="~/state"),
            infra._resolve_config_path,
            lambda: infra._resolve_config_path("~/openclaw.json"),
        ):
            with pytest.raises(ValueError, match="home directory is unavailable or blank"):
                fn()

        spaced_cfg = tmp_path / "iso state " / "openclaw.json"
        monkeypatch.setenv("OPENCLAW_CONFIG", str(spaced_cfg))
        assert infra._resolve_config_path() == str(spaced_cfg)
        assert skill_generator.resolve_openclaw_dir() == spaced_cfg.parent
        with pytest.raises(ValueError, match="must not be empty"):
            infra._resolve_config_path("   ")
        for bad in ("bad\x00.json", "bad\n.json", "bad\x85.json"):
            with pytest.raises(ValueError, match="control characters"):
                infra._resolve_config_path(bad)
            with pytest.raises(ValueError, match="control characters"):
                skill_generator.resolve_openclaw_dir(openclaw_dir=bad)

    def test_gateway_checks_and_restart_reject_invalid_paths_before_side_effects(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ce_runner import infra

        blocker, cfg_dir = tmp_path / "not_a_dir", tmp_path / "cfg_dir"
        blocker.write_text("x", encoding="utf-8")
        cfg_dir.mkdir()
        for key in ("HOME", "USERPROFILE", "HOMEPATH", "HOMEDRIVE"):
            monkeypatch.setenv(key, "")
        with (
            patch.object(infra.httpx, "get") as mock_get,
            patch.object(infra, "_gateway_env", return_value={}),
            patch.object(infra, "_check_user_bus") as mock_bus,
            patch.object(infra, "atomic_write_config") as mock_write,
            patch.object(infra.subprocess, "run") as mock_run,
        ):
            for bad in ("   ", "~/openclaw.json", "bad\x85.json", str(cfg_dir), f"{blocker}/", str(blocker / "openclaw.json")):
                assert infra.check_gateway(bad) == 0
                with pytest.raises(ValueError):
                    infra.restart_gateway(bad, 18789)
            assert not (mock_get.called or mock_bus.called or mock_write.called or mock_run.called)


class TestServiceExecFailures:
    @pytest.mark.parametrize("argv", [["_service_exec.py", ""], ["_service_exec.py", "   "], ["_service_exec.py", "a\x00b"]])
    def test_service_exec_rejects_blank_or_nul_command(self, monkeypatch, capsys, argv: list[str]) -> None:
        from ce_runner import _service_exec

        monkeypatch.setattr(_service_exec.sys, "argv", argv)
        with pytest.raises(SystemExit) as exc:
            _service_exec.main()
        assert exc.value.code == 2
        assert "non-empty command" in capsys.readouterr().err

    @pytest.mark.parametrize("exc_obj", [ValueError("EINVAL"), PermissionError("EPERM")])
    def test_service_exec_exits_before_exec_when_supported_rlimit_as_fails(
        self, monkeypatch, capsys, exc_obj: Exception
    ) -> None:
        from ce_runner import _service_exec

        fake_resource = SimpleNamespace(
            RLIMIT_AS=9, RLIM_INFINITY=-1, getrlimit=lambda _res: (-1, -1),
            setrlimit=lambda _res, _val: (_ for _ in ()).throw(exc_obj),
        )
        exec_calls: list[tuple[str, list[str]]] = []
        monkeypatch.setattr(_service_exec, "resource", fake_resource)
        monkeypatch.setattr(_service_exec.sys, "argv", ["_service_exec.py", "echo", "hi"])
        monkeypatch.setattr(_service_exec.os, "execvp", lambda f, a: exec_calls.append((f, a)))
        with pytest.raises(SystemExit) as exc:
            _service_exec.main()
        assert exc.value.code == 1
        assert exec_calls == []
        assert "failed to set RLIMIT_AS" in capsys.readouterr().err

    def test_service_exec_runs_when_rlimit_as_unsupported_on_platform(self, monkeypatch) -> None:
        from ce_runner import _service_exec

        exec_calls: list[tuple[str, list[str]]] = []
        monkeypatch.setattr(_service_exec, "resource", SimpleNamespace())
        monkeypatch.setattr(_service_exec.sys, "argv", ["_service_exec.py", "echo", "hi"])
        monkeypatch.setattr(_service_exec.os, "execvp", lambda f, a: exec_calls.append((f, a)))
        _service_exec.main()
        assert exec_calls == [("echo", ["echo", "hi"])]

    @pytest.mark.parametrize(("exc_obj", "expected_code"), [
        (FileNotFoundError("missing"), 127), (PermissionError("denied"), 126), (IsADirectoryError("dir"), 126),
    ])
    def test_service_exec_maps_execvp_failures_to_posix_exit_codes(
        self, monkeypatch, capsys, exc_obj: OSError, expected_code: int
    ) -> None:
        from ce_runner import _service_exec

        monkeypatch.setattr(_service_exec, "resource", None)
        monkeypatch.setattr(_service_exec.sys, "argv", ["_service_exec.py", "missing-bin"])
        monkeypatch.setattr(_service_exec.os, "execvp", lambda f, a: (_ for _ in ()).throw(exc_obj))
        with pytest.raises(SystemExit) as exc:
            _service_exec.main()
        assert exc.value.code == expected_code and "missing-bin" in capsys.readouterr().err


def test_cleanup_task_skill_ignores_unlink_errors_and_continues(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from ce_runner.skill_generator import cleanup_task_skill

    state = tmp_path / "state"
    (state / "mcporter").mkdir(parents=True)
    workspace = state / "workspace-claweval-t001"
    workspace.mkdir()
    mcporter = state / "mcporter" / "claw-eval-t001.json"
    mcporter.write_text("{}", encoding="utf-8")
    tools_md = workspace / "TOOLS.md"
    tools_md.write_text("# tools", encoding="utf-8")

    original = Path.unlink

    def deny_mcporter(self: Path, *args: object, **kwargs: object) -> None:
        if self == mcporter:
            raise PermissionError(13, "denied", str(self))
        original(self, *args, **kwargs)  # type: ignore[arg-type]

    with (
        caplog.at_level(logging.WARNING, logger="ce_runner.skill_generator"),
        patch.object(Path, "unlink", deny_mcporter),
    ):
        cleanup_task_skill("T001", openclaw_dir=state)

    assert mcporter.exists()
    assert not tools_md.exists()
    assert str(mcporter) in caplog.text
    assert "denied" in caplog.text
