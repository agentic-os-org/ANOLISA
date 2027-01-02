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

"""Offline unit tests for atomic OpenClaw config writes and isolated path resolution.

Covers:
- ``ce_runner.infra.restart_gateway``: atomic UTF-8 write + ``.last-good``/``.bak`` sync.
- ``ce_runner.infra.cleanup_config``: explicit ``config_path`` precedence with ``context``.
- ``scripts/check_openclaw_env.py``: ``OPENCLAW_CONFIG`` env / ``--config`` flag,
  case-insensitive ``claweval-*`` matching, and atomic UTF-8 write + backup sync.
- ``ce_runner.tool_injector`` & ``ce_runner.skill_generator``: state directory
  resolution from ``config_path`` / ``OPENCLAW_CONFIG`` with ``~/.openclaw`` fallback.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

CHECK_ENV_SCRIPT = REPO_ROOT / "scripts" / "check_openclaw_env.py"


def _load_check_openclaw_env(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str = "check_openclaw_env_atomic_test",
) -> ModuleType:
    spec = importlib.util.spec_from_file_location(module_name, CHECK_ENV_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, mod)
    spec.loader.exec_module(mod)
    return mod


class TestRestartGatewayAtomicWrite:
    """Verify restart_gateway writes gateway.mode atomically and syncs backups."""

    def test_sets_local_mode_atomically_and_refreshes_backups(self, tmp_path: Path) -> None:
        from ce_runner import infra
        from ce_runner._common import atomic_write_config

        cfg_path = tmp_path / "openclaw.json"
        initial = {"gateway": {"port": 18789}, "meta": {"note": "中文配置"}}
        cfg_path.write_text(json.dumps(initial, ensure_ascii=False), encoding="utf-8")

        stale = json.dumps({"gateway": {"port": 18789}, "stale": True})
        last_good = Path(str(cfg_path) + ".last-good")
        bak = Path(str(cfg_path) + ".bak")
        last_good.write_text(stale, encoding="utf-8")
        bak.write_text(stale, encoding="utf-8")

        ok_proc = MagicMock(returncode=0, stdout=b"", stderr=b"")
        ok_resp = MagicMock(status_code=200)

        with (
            patch.object(infra, "_check_user_bus"),
            patch.object(infra, "atomic_write_config", wraps=atomic_write_config) as spy_write,
            patch.object(infra.subprocess, "run", return_value=ok_proc),
            patch.object(infra.httpx, "get", return_value=ok_resp),
            patch.object(infra.time, "sleep"),
        ):
            assert infra.restart_gateway(str(cfg_path), 18789) is True

        spy_write.assert_called_once()
        expected = {"gateway": {"port": 18789, "mode": "local"}, "meta": {"note": "中文配置"}}
        assert json.loads(cfg_path.read_text(encoding="utf-8")) == expected
        assert json.loads(last_good.read_text(encoding="utf-8")) == expected
        assert json.loads(bak.read_text(encoding="utf-8")) == expected
        assert list(tmp_path.glob(".openclaw-cfg-*.tmp")) == []

    def test_replace_failure_preserves_original_config_and_cleans_temp(
        self, tmp_path: Path
    ) -> None:
        from ce_runner import infra

        cfg_path = tmp_path / "openclaw.json"
        original_bytes = b'{"gateway": {"port": 18789}}\n'
        cfg_path.write_bytes(original_bytes)

        with (
            patch.object(infra, "_check_user_bus"),
            patch("os.replace", side_effect=OSError("simulated replace failure")),
            pytest.raises(OSError, match="simulated replace failure"),
        ):
            infra.restart_gateway(str(cfg_path), 18789)

        assert cfg_path.read_bytes() == original_bytes
        assert list(tmp_path.glob(".openclaw-cfg-*.tmp")) == []

    def test_skips_write_when_gateway_mode_already_set(self, tmp_path: Path) -> None:
        from ce_runner import infra

        cfg_path = tmp_path / "openclaw.json"
        cfg_path.write_text(
            json.dumps({"gateway": {"port": 18789, "mode": "local"}}),
            encoding="utf-8",
        )
        ok_proc = MagicMock(returncode=0, stdout=b"", stderr=b"")
        ok_resp = MagicMock(status_code=200)

        with (
            patch.object(infra, "_check_user_bus"),
            patch.object(infra, "atomic_write_config") as mock_write,
            patch.object(infra.subprocess, "run", return_value=ok_proc),
            patch.object(infra.httpx, "get", return_value=ok_resp),
            patch.object(infra.time, "sleep"),
        ):
            assert infra.restart_gateway(str(cfg_path), 18789) is True

        mock_write.assert_not_called()


class TestCleanupConfigPathResolution:
    """Verify cleanup_config respects explicit config_path even when context is provided."""

    def test_explicit_config_path_overrides_default_when_context_provided(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from ce_runner import infra
        from ce_runner.tool_injector import ToolInjectionContext

        default_dir = tmp_path / "default_state"
        isolated_dir = tmp_path / "isolated_state"
        default_dir.mkdir()
        isolated_dir.mkdir()

        payload = {
            "agents": {"list": [{"id": "claweval-t001"}, {"id": "main"}]},
            "mcp": {
                "servers": {
                    "ce-mock-t001": {"command": "python"},
                    "user-srv": {"command": "node"},
                }
            },
        }
        default_cfg = default_dir / "openclaw.json"
        isolated_cfg = isolated_dir / "openclaw.json"
        default_cfg.write_text(json.dumps(payload), encoding="utf-8")
        isolated_cfg.write_text(json.dumps(payload), encoding="utf-8")

        # Seed isolated and default sidecar artifacts to verify strict isolation
        for state_dir in (default_dir, isolated_dir):
            (state_dir / "mcporter").mkdir()
            (state_dir / "mcporter" / "claw-eval-t001.json").write_text("{}", encoding="utf-8")
            ws_dir = state_dir / "workspace-claweval-t001"
            ws_dir.mkdir()
            (ws_dir / "TOOLS.md").write_text("# tools", encoding="utf-8")
            (state_dir / "agents" / "claweval-t001").mkdir(parents=True)

        monkeypatch.setattr(infra, "OPENCLAW_CONFIG", str(default_cfg))
        monkeypatch.setenv("OPENCLAW_CONFIG", str(default_cfg))

        ctx = ToolInjectionContext(
            task_id="T001",
            agent_id="claweval-t001",
            mcp_name="ce-mock-t001",
        )
        infra.cleanup_config(context=ctx, config_path=str(isolated_cfg), skip_dirs=False)

        # Isolated config and artifacts are cleaned
        iso_after = json.loads(isolated_cfg.read_text(encoding="utf-8"))
        assert [a["id"] for a in iso_after["agents"]["list"]] == ["main"]
        assert "ce-mock-t001" not in iso_after["mcp"]["servers"]
        assert "user-srv" in iso_after["mcp"]["servers"]
        assert not (isolated_dir / "mcporter" / "claw-eval-t001.json").exists()
        assert not (isolated_dir / "workspace-claweval-t001").exists()
        assert not (isolated_dir / "agents" / "claweval-t001").exists()

        # Default config and artifacts remain untouched
        default_after = json.loads(default_cfg.read_text(encoding="utf-8"))
        assert [a["id"] for a in default_after["agents"]["list"]] == ["claweval-t001", "main"]
        assert "ce-mock-t001" in default_after["mcp"]["servers"]
        assert (default_dir / "mcporter" / "claw-eval-t001.json").exists()
        assert (default_dir / "workspace-claweval-t001").exists()

    def test_falls_back_to_context_config_path_when_arg_omitted(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from ce_runner import infra
        from ce_runner.tool_injector import ToolInjectionContext

        default_cfg = tmp_path / "default" / "openclaw.json"
        ctx_cfg = tmp_path / "ctx" / "openclaw.json"
        default_cfg.parent.mkdir()
        ctx_cfg.parent.mkdir()

        payload = {
            "agents": {"list": [{"id": "claweval-t002"}, {"id": "keep"}]},
            "mcp": {"servers": {"ce-mock-t002": {"command": "python"}}},
        }
        default_cfg.write_text(json.dumps(payload), encoding="utf-8")
        ctx_cfg.write_text(json.dumps(payload), encoding="utf-8")

        monkeypatch.setattr(infra, "OPENCLAW_CONFIG", str(default_cfg))
        ctx = ToolInjectionContext(
            task_id="T002",
            agent_id="claweval-t002",
            mcp_name="ce-mock-t002",
            config_path=str(ctx_cfg),
        )
        infra.cleanup_config(context=ctx, skip_dirs=True)

        ctx_agents = json.loads(ctx_cfg.read_text(encoding="utf-8"))["agents"]["list"]
        default_agents = json.loads(default_cfg.read_text(encoding="utf-8"))["agents"]["list"]
        assert [a["id"] for a in ctx_agents] == ["keep"]
        assert [a["id"] for a in default_agents] == ["claweval-t002", "keep"]

    def test_batch_cleanup_cleans_isolated_skills_not_home(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from ce_runner import infra

        fake_home = tmp_path / "home"
        home_openclaw = fake_home / ".openclaw"
        iso_dir = tmp_path / "isolated"
        for root in (home_openclaw, iso_dir):
            (root / "mcporter").mkdir(parents=True)
            (root / "mcporter" / "claw-eval-t003.json").write_text("{}", encoding="utf-8")
            (root / "workspace-claweval-t003").mkdir()
            (root / "workspace-claweval-t003" / "TOOLS.md").write_text("# tools", encoding="utf-8")

        iso_cfg = iso_dir / "openclaw.json"
        iso_cfg.write_text(
            json.dumps({
                "agents": {"list": [{"id": "ClawEval-T003"}, {"id": "main"}]},
                "mcp": {"servers": {"ce-mock-t003": {"command": "python"}}},
                "tools": {"profile": "minimal"},
            }),
            encoding="utf-8",
        )

        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)

        infra.cleanup_config(context=None, config_path=str(iso_cfg), skip_dirs=True)

        assert not (iso_dir / "mcporter" / "claw-eval-t003.json").exists()
        assert not (iso_dir / "workspace-claweval-t003" / "TOOLS.md").exists()
        assert (home_openclaw / "mcporter" / "claw-eval-t003.json").exists()
        assert (home_openclaw / "workspace-claweval-t003" / "TOOLS.md").exists()

    def test_batch_cleanup_deletes_dirs_when_skill_hook_is_one_arg_stub(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from ce_runner import infra

        iso_dir = tmp_path / "isolated"
        iso_dir.mkdir()
        iso_cfg = iso_dir / "openclaw.json"
        iso_cfg.write_text(
            json.dumps({
                "agents": {"list": [{"id": "claweval-t004"}, {"id": "main"}]},
                "mcp": {"servers": {}},
                "tools": {"profile": "minimal"},
            }),
            encoding="utf-8",
        )
        workspace = iso_dir / "workspace-claweval-t004"
        workspace.mkdir()
        agent_dir = iso_dir / "agents" / "claweval-t004"
        agent_dir.mkdir(parents=True)
        source = agent_dir / "original.jsonl"
        source.write_text('{"type":"session"}\n', encoding="utf-8")

        seen: list[str] = []
        monkeypatch.setattr(infra, "OPENCLAW_CONFIG", str(iso_cfg))
        monkeypatch.setattr(infra, "cleanup_task_skill", lambda tid: seen.append(tid))

        infra.cleanup_config(context=None, skip_dirs=False)

        assert seen == ["t004"]
        assert not workspace.exists()
        assert not source.exists()
        assert not agent_dir.exists()

    def test_batch_cleanup_preserves_user_tools_settings(self, tmp_path: Path) -> None:
        from ce_runner import infra

        iso_cfg = tmp_path / "openclaw.json"
        iso_cfg.write_text(
            json.dumps({
                "agents": {"list": [{"id": "claweval-t005"}, {"id": "main"}]},
                "mcp": {"servers": {"ce-mock-t005": {"command": "python"}, "user-mcp": {"command": "node"}}},
                "tools": {"profile": "minimal", "web": {"enabled": True}, "deny": ["custom-deny"]},
            }),
            encoding="utf-8",
        )
        infra.cleanup_config(context=None, config_path=str(iso_cfg), skip_dirs=True)

        saved = json.loads(iso_cfg.read_text(encoding="utf-8"))
        assert saved["agents"]["list"] == [{"id": "main"}]
        assert list(saved["mcp"]["servers"].keys()) == ["user-mcp"]
        assert saved["tools"] == {
            "profile": "minimal",
            "web": {"enabled": True},
            "deny": ["custom-deny"],
        }

    def test_batch_cleanup_uses_default_only_for_absent_tools(
        self, tmp_path: Path
    ) -> None:
        from ce_runner import infra

        cfg = tmp_path / "openclaw.json"
        cfg.write_text(
            json.dumps({"agents": {"list": [{"id": "main"}]}}), encoding="utf-8"
        )
        infra.cleanup_config(config_path=str(cfg), skip_dirs=True)

        saved = json.loads(cfg.read_text(encoding="utf-8"))
        assert saved["tools"] == {"profile": "coding"}
        assert saved["agents"]["list"] == [{"id": "main"}]

    def test_batch_cleanup_tolerates_null_sections_and_logs_non_dict_root(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from ce_runner import infra

        logs: list[str] = []
        monkeypatch.setattr(infra, "log", logs.append)

        null_cfg = tmp_path / "null_sections.json"
        null_cfg.write_text(json.dumps({"agents": {"list": None}, "mcp": None, "tools": None}), encoding="utf-8")
        infra.cleanup_config(context=None, config_path=str(null_cfg), skip_dirs=True)
        saved = json.loads(null_cfg.read_text(encoding="utf-8"))
        assert saved["agents"]["list"] == []
        assert saved["tools"] is None
        assert logs == []

        non_dict_cfg = tmp_path / "list_root.json"
        non_dict_cfg.write_text('["not-an-object"]\n', encoding="utf-8")
        infra.cleanup_config(context=None, config_path=str(non_dict_cfg), skip_dirs=True)
        assert non_dict_cfg.read_text(encoding="utf-8") == '["not-an-object"]\n'
        assert len(logs) == 1 and "Expected JSON object" in logs[0]


class TestCheckOpenclawEnvAtomicAndPaths:
    """Verify check_openclaw_env env/CLI paths, case-insensitive cleanup, and atomic writes."""

    def test_respects_openclaw_config_env_and_mixed_case_agents(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        fake_home = tmp_path / "home"
        home_openclaw = fake_home / ".openclaw"
        home_openclaw.mkdir(parents=True)
        home_cfg = home_openclaw / "openclaw.json"
        home_payload = {"agents": {"list": [{"id": "claweval-home-untouched"}]}}
        home_cfg.write_text(json.dumps(home_payload), encoding="utf-8")

        iso_dir = tmp_path / "isolated"
        iso_dir.mkdir()
        iso_cfg = iso_dir / "openclaw.json"
        iso_cfg.write_text(
            json.dumps({
                "agents": {
                    "list": [
                        {"id": "ClawEval-MixCase"},
                        {"id": "CLAWEVAL-UPPER"},
                        {"id": "claweval-lower"},
                        {"id": "keep-agent"},
                        {"id": None},
                    ]
                },
                "mcp": {
                    "servers": {
                        "ce-mock-t1": {"command": "python"},
                        "user-mcp": {"command": "node"},
                    }
                },
                "tools": {"profile": "minimal", "alsoAllow": ["x"]},
            }),
            encoding="utf-8",
        )
        (iso_dir / "workspace-ClawEval-MixCase").mkdir()
        (iso_dir / "agents" / "ClawEval-MixCase").mkdir(parents=True)
        (iso_dir / "mcporter").mkdir()
        (iso_dir / "mcporter" / "claw-eval-mixcase.json").write_text("{}", encoding="utf-8")

        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("OPENCLAW_CONFIG", str(iso_cfg))
        mod = _load_check_openclaw_env(monkeypatch, "check_openclaw_env_env_test")

        cfg_issues = mod.check_config()
        assert any(
            "ClawEval-MixCase" in msg
            and "CLAWEVAL-UPPER" in msg
            and "claweval-lower" in msg
            for msg in cfg_issues
        )
        fs_issues = mod.check_filesystem()
        assert len(fs_issues) == 3
        assert all(str(iso_dir) in msg for msg in fs_issues)

        with (
            patch.object(mod, "_fix_processes", return_value=[]),
            patch.object(mod, "_fix_docker_containers", return_value=[]),
            patch.object(mod, "check_processes", return_value=[]),
            patch.object(mod, "check_docker_containers", return_value=[]),
        ):
            assert mod.fix_env() is True

        saved = json.loads(iso_cfg.read_text(encoding="utf-8"))
        assert [a.get("id") for a in saved["agents"]["list"]] == ["keep-agent", None]
        assert list(saved["mcp"]["servers"].keys()) == ["user-mcp"]
        assert saved["tools"] == {"profile": "coding"}
        assert mod.check_config() == []
        assert mod.check_filesystem() == []
        # Default HOME config was never touched
        assert json.loads(home_cfg.read_text(encoding="utf-8")) == home_payload

        # Unsetting OPENCLAW_CONFIG dynamically falls back to ~/.openclaw/openclaw.json
        monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
        assert mod.resolve_openclaw_config_path() == home_cfg

    def test_cli_config_flag_overrides_env_var(self, tmp_path: Path, monkeypatch) -> None:
        env_dir = tmp_path / "env_state"
        cli_dir = tmp_path / "cli_state"
        env_dir.mkdir()
        cli_dir.mkdir()

        env_cfg = env_dir / "openclaw.json"
        cli_cfg = cli_dir / "openclaw.json"
        polluted = {
            "agents": {"list": [{"id": "ClawEval-CliTarget"}, {"id": "main"}]},
            "mcp": {"servers": {}},
            "tools": {},
        }
        env_cfg.write_text(json.dumps(polluted), encoding="utf-8")
        cli_cfg.write_text(json.dumps(polluted), encoding="utf-8")

        monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
        mod = _load_check_openclaw_env(monkeypatch, "check_openclaw_env_cli_test")

        with (
            patch.object(sys, "argv", [str(CHECK_ENV_SCRIPT), "--config", str(cli_cfg), "--fix"]),
            patch.object(mod, "_fix_processes", return_value=[]),
            patch.object(mod, "_fix_docker_containers", return_value=[]),
            patch.object(mod, "check_processes", return_value=[]),
            patch.object(mod, "check_docker_containers", return_value=[]),
            pytest.raises(SystemExit) as exc,
        ):
            mod.main()

        assert exc.value.code == 0
        cli_agents = json.loads(cli_cfg.read_text(encoding="utf-8"))["agents"]["list"]
        env_agents = json.loads(env_cfg.read_text(encoding="utf-8"))["agents"]["list"]
        assert [a["id"] for a in cli_agents] == ["main"]
        assert [a["id"] for a in env_agents] == ["ClawEval-CliTarget", "main"]

    def test_fix_env_writes_atomically_utf8_and_syncs_backups_on_shrink(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        iso_cfg = tmp_path / "openclaw.json"
        bloated = {
            "agents": {
                "list": [
                    {"id": f"ClawEval-Task{i}", "tools": {"allow": [f"ce-mock-{i}__tool"] * 5}}
                    for i in range(40)
                ] + [{"id": "main"}],
            },
            "mcp": {"servers": {f"ce-mock-task{i}": {"command": "python"} for i in range(40)}},
            "tools": {"profile": "minimal"},
            "meta": {"label": "隔离环境配置"},
        }
        bloated_text = json.dumps(bloated, indent=2, ensure_ascii=False)
        iso_cfg.write_text(bloated_text, encoding="utf-8")
        last_good = Path(str(iso_cfg) + ".last-good")
        bak = Path(str(iso_cfg) + ".bak")
        last_good.write_text(bloated_text, encoding="utf-8")
        bak.write_text(bloated_text, encoding="utf-8")

        monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
        mod = _load_check_openclaw_env(monkeypatch, "check_openclaw_env_atomic_sync_test")

        with (
            patch.object(mod, "_fix_processes", return_value=[]),
            patch.object(mod, "_fix_docker_containers", return_value=[]),
            patch.object(mod, "check_processes", return_value=[]),
            patch.object(mod, "check_docker_containers", return_value=[]),
        ):
            assert mod.fix_env(config_path=iso_cfg) is True

        raw = iso_cfg.read_text(encoding="utf-8")
        assert raw.endswith("\n")
        assert "隔离环境配置" in raw
        assert len(raw) < len(bloated_text) * 0.5  # >50% shrink scenario

        cleaned = json.loads(raw)
        assert cleaned == {
            "agents": {"list": [{"id": "main"}]},
            "mcp": {"servers": {}},
            "tools": {"profile": "coding"},
            "meta": {"label": "隔离环境配置"},
        }
        assert json.loads(last_good.read_text(encoding="utf-8")) == cleaned
        assert json.loads(bak.read_text(encoding="utf-8")) == cleaned
        assert list(tmp_path.glob(".openclaw-cfg-*.tmp")) == []

    def test_atomic_write_failure_preserves_original_and_cleans_temp(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        mod = _load_check_openclaw_env(monkeypatch, "check_openclaw_env_fail_test")
        cfg_path = tmp_path / "openclaw.json"
        original = b'{"keep": "original"}\n'
        cfg_path.write_bytes(original)

        with (
            patch.object(mod.os, "replace", side_effect=OSError("disk full")),
            pytest.raises(OSError, match="disk full"),
        ):
            mod.atomic_write_config(cfg_path, {"updated": True})

        assert cfg_path.read_bytes() == original
        assert list(tmp_path.glob(".openclaw-cfg-*.tmp")) == []

    def test_atomic_write_preserves_symlink_mode_and_0600_backups(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        if not hasattr(os, "symlink"):
            pytest.skip("symlinks are unavailable")

        mod = _load_check_openclaw_env(monkeypatch, "check_openclaw_env_symlink_test")
        target = tmp_path / "actual-config.json"
        target.write_text('{"old": true}\n', encoding="utf-8")
        target.chmod(0o640)
        link = tmp_path / "openclaw.json"
        try:
            link.symlink_to(target)
        except OSError as exc:
            pytest.skip(f"symlinks are unavailable: {exc}")

        mod.atomic_write_config(link, {"new": True})

        assert link.is_symlink()
        assert json.loads(target.read_text(encoding="utf-8")) == {"new": True}
        assert stat.S_IMODE(target.stat().st_mode) == 0o640
        for suffix in (".last-good", ".bak"):
            backup = Path(str(target) + suffix)
            assert json.loads(backup.read_text(encoding="utf-8")) == {"new": True}
            assert stat.S_IMODE(backup.stat().st_mode) == 0o600
        assert list(tmp_path.glob(".openclaw-cfg-*.tmp")) == []


class TestToolInjectorAndSkillGeneratorStateDir:
    """Verify ToolInjector and skill_generator derive state dir from config/env."""

    def test_tool_injector_configure_uses_isolated_workspace_dir(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from ce_runner.tool_injector import ToolInjector

        fake_home = tmp_path / "home"
        fake_home.mkdir()
        iso_dir = tmp_path / "isolated_openclaw"
        iso_dir.mkdir()
        iso_cfg = iso_dir / "openclaw.json"
        iso_cfg.write_text(
            json.dumps({
                "agents": {"defaults": {"maxConcurrent": 4}, "list": []},
                "mcp": {"servers": {}},
            }),
            encoding="utf-8",
        )
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T042_iso\ntools:\n  - name: demo_tool\n", encoding="utf-8")

        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)

        injector = ToolInjector(str(iso_cfg))
        with (
            patch("ce_runner.tool_injector.init_config_defaults"),
            patch("ce_runner.tool_injector.subprocess.run") as mock_run,
        ):
            ctx = injector.configure(str(task_yaml))

        assert ctx.config_path == str(iso_cfg)
        mock_run.assert_called_once()
        cmd = mock_run.call_args.args[0]
        ws_idx = cmd.index("--workspace")
        expected_ws = str(iso_dir / f"workspace-{ctx.agent_id.lower()}")
        assert cmd[ws_idx + 1] == expected_ws
        assert str(fake_home) not in cmd[ws_idx + 1]

    def test_tool_injector_state_dir_env_and_home_fallback(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from ce_runner.tool_injector import ToolInjector, resolve_openclaw_state_dir

        fake_home = tmp_path / "home"
        fake_home.mkdir()
        iso_cfg = tmp_path / "env_state" / "openclaw.json"

        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("OPENCLAW_CONFIG", str(iso_cfg))
        assert resolve_openclaw_state_dir() == iso_cfg.parent
        assert ToolInjector()._state_dir() == iso_cfg.parent

        monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
        assert resolve_openclaw_state_dir() == fake_home / ".openclaw"
        assert ToolInjector()._state_dir() == fake_home / ".openclaw"

    def test_tool_injector_cleanup_cleans_isolated_skill_files_only(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from ce_runner.tool_injector import ToolInjectionContext, ToolInjector

        fake_home = tmp_path / "home"
        home_state = fake_home / ".openclaw"
        iso_state = tmp_path / "iso_state"

        for root in (home_state, iso_state):
            (root / "mcporter").mkdir(parents=True)
            (root / "mcporter" / "claw-eval-t077.json").write_text("{}", encoding="utf-8")
            (root / "workspace-claweval-t077").mkdir()
            (root / "workspace-claweval-t077" / "TOOLS.md").write_text("# tools", encoding="utf-8")

        iso_cfg = iso_state / "openclaw.json"
        iso_cfg.write_text(
            json.dumps({
                "agents": {"list": [{"id": "claweval-t077"}]},
                "mcp": {"servers": {"ce-mock-t077": {"command": "python"}}},
            }),
            encoding="utf-8",
        )

        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)

        injector = ToolInjector(str(iso_cfg))
        ctx = ToolInjectionContext(
            task_id="T077",
            agent_id="claweval-t077",
            mcp_name="ce-mock-t077",
            config_path=str(iso_cfg),
        )
        injector.cleanup(ctx, skip_dirs=True)

        # Isolated skill artifacts removed; home artifacts untouched
        assert not (iso_state / "mcporter" / "claw-eval-t077.json").exists()
        assert not (iso_state / "workspace-claweval-t077" / "TOOLS.md").exists()
        assert (home_state / "mcporter" / "claw-eval-t077.json").exists()
        assert (home_state / "workspace-claweval-t077" / "TOOLS.md").exists()

    def test_skill_generator_respects_openclaw_config_and_fallback(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from ce_runner.skill_generator import cleanup_task_skill, resolve_openclaw_dir

        fake_home = tmp_path / "home"
        home_state = fake_home / ".openclaw"
        iso_state = tmp_path / "iso_skill"
        explicit_state = tmp_path / "explicit_skill"

        for root in (home_state, iso_state, explicit_state):
            (root / "mcporter").mkdir(parents=True)
            (root / "mcporter" / "claw-eval-t099.json").write_text("{}", encoding="utf-8")
            (root / "workspace-claweval-t099").mkdir()
            (root / "workspace-claweval-t099" / "TOOLS.md").write_text("# tools", encoding="utf-8")

        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("OPENCLAW_CONFIG", str(iso_state / "openclaw.json"))

        # Explicit config_path wins over OPENCLAW_CONFIG env var
        assert resolve_openclaw_dir(config_path=explicit_state / "openclaw.json") == explicit_state
        cleanup_task_skill("T099", config_path=explicit_state / "openclaw.json")
        assert not (explicit_state / "mcporter" / "claw-eval-t099.json").exists()
        assert not (explicit_state / "workspace-claweval-t099" / "TOOLS.md").exists()
        assert (iso_state / "mcporter" / "claw-eval-t099.json").exists()

        # OPENCLAW_CONFIG env var wins over ~/.openclaw
        assert resolve_openclaw_dir() == iso_state
        cleanup_task_skill("T099")
        assert not (iso_state / "mcporter" / "claw-eval-t099.json").exists()
        assert not (iso_state / "workspace-claweval-t099" / "TOOLS.md").exists()
        assert (home_state / "mcporter" / "claw-eval-t099.json").exists()
        assert (home_state / "workspace-claweval-t099" / "TOOLS.md").exists()

        # Fallback to ~/.openclaw when OPENCLAW_CONFIG is unset
        monkeypatch.delenv("OPENCLAW_CONFIG", raising=False)
        assert resolve_openclaw_dir() == home_state
        cleanup_task_skill("T099")
        assert not (home_state / "mcporter" / "claw-eval-t099.json").exists()
        assert not (home_state / "workspace-claweval-t099" / "TOOLS.md").exists()
