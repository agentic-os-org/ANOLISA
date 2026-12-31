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

"""Regression tests for helper script config isolation, UTF-8 I/O, and atomic YAML writes.

Covers issue #12044 across:
- ``scripts/configure_openclaw.py``
- ``scripts/configure_model.py``
- ``scripts/setup_env.py``
- ``scripts/prompt_task.py``
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import stat
import subprocess
import sys
import types
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(REPO_ROOT / "src"))


def _set_fake_home(monkeypatch: pytest.MonkeyPatch, fake_home: Path) -> None:
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))


def _load_script(
    monkeypatch: pytest.MonkeyPatch,
    script_name: str,
    module_name: str,
) -> ModuleType:
    script_path = SCRIPTS_DIR / script_name
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module


class TestConfigureOpenclawIsolationAndUtf8:
    """Verify configure_openclaw.py honours OPENCLAW_CONFIG, --config, ~, and UTF-8."""

    def test_respects_openclaw_config_env_with_tilde_and_utf8(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_home = tmp_path / "home"
        _set_fake_home(monkeypatch, fake_home)

        default_cfg = fake_home / ".openclaw" / "openclaw.json"
        default_cfg.parent.mkdir(parents=True)
        default_payload = {"untouched": "默认配置不应被修改"}
        default_cfg.write_text(
            json.dumps(default_payload, ensure_ascii=False), encoding="utf-8"
        )

        custom_cfg = fake_home / ".isolated-oc" / "openclaw.json"
        custom_cfg.parent.mkdir(parents=True)
        custom_cfg.write_text(
            json.dumps(
                {
                    "meta": {"note": "中文配置与表情 🚀"},
                    "models": {
                        "providers": {
                            "dashscope": {
                                "models": [{"id": "qwen-plus", "contextWindow": 64000}]
                            }
                        }
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        monkeypatch.setenv("OPENCLAW_CONFIG", "~/.isolated-oc/openclaw.json")
        mod = _load_script(monkeypatch, "configure_openclaw.py", "cfg_oc_env_test")
        mod.main([])

        saved = json.loads(custom_cfg.read_text(encoding="utf-8"))
        assert saved["meta"]["note"] == "中文配置与表情 🚀"
        assert (
            saved["models"]["providers"]["dashscope"]["models"][0]["contextWindow"]
            == 256000
        )
        assert saved["gateway"]["port"] == 18789
        assert json.loads(default_cfg.read_text(encoding="utf-8")) == default_payload

    def test_cli_config_flag_overrides_env_var_and_expands_tilde(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_home = tmp_path / "home"
        _set_fake_home(monkeypatch, fake_home)

        env_cfg = fake_home / "env-oc" / "openclaw.json"
        cli_cfg = fake_home / "cli-oc" / "openclaw.json"
        env_cfg.parent.mkdir(parents=True)
        cli_cfg.parent.mkdir(parents=True)
        env_cfg.write_text('{"marker": "env"}', encoding="utf-8")
        cli_cfg.write_text('{"marker": "cli-中文"}', encoding="utf-8")

        monkeypatch.setenv("OPENCLAW_CONFIG", str(env_cfg))
        mod = _load_script(monkeypatch, "configure_openclaw.py", "cfg_oc_cli_test")
        mod.main(["--config", "~/cli-oc/openclaw.json"])

        cli_saved = json.loads(cli_cfg.read_text(encoding="utf-8"))
        assert cli_saved["marker"] == "cli-中文"
        assert cli_saved["agents"]["defaults"]["skipBootstrap"] is True
        assert json.loads(env_cfg.read_text(encoding="utf-8")) == {"marker": "env"}

    def test_write_config_atomically_expands_tilde_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_home = tmp_path / "home"
        _set_fake_home(monkeypatch, fake_home)
        target_dir = fake_home / "atomic-tilde"
        target_dir.mkdir(parents=True)
        target_file = target_dir / "openclaw.json"
        target_file.write_text('{"old": 1}', encoding="utf-8")

        mod = _load_script(monkeypatch, "configure_openclaw.py", "cfg_oc_tilde_write")
        mod.write_config_atomically({"note": "原子写入"}, Path("~/atomic-tilde/openclaw.json"))

        assert json.loads(target_file.read_text(encoding="utf-8")) == {"note": "原子写入"}
        assert list(target_dir.glob(".openclaw.json.*.tmp")) == []


class TestConfigureModelUtf8TildeAndAtomicSave:
    """Verify configure_model.py UTF-8 I/O, ~ expansion, and atomic YAML writes."""

    def test_save_and_load_yaml_utf8_atomic_and_private_default_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_script(monkeypatch, "configure_model.py", "cfg_model_utf8_test")
        cfg = tmp_path / "config.yaml"
        payload = {
            "model": {
                "api_key": "sk-secret-密钥",
                "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                "model_id": "qwen-中文模型",
            }
        }
        mod.save_yaml(cfg, payload)

        assert mod.load_yaml(cfg) == payload
        assert list(tmp_path.glob(".config.yaml.*.tmp")) == []
        if os.name != "nt":
            assert stat.S_IMODE(cfg.stat().st_mode) == 0o600

    def test_save_yaml_preserves_symlink_mode_and_cleans_temp_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_script(monkeypatch, "configure_model.py", "cfg_model_atomic_test")
        target = tmp_path / "real_config.yaml"
        original_text = "model:\n  api_key: keep-me\n"
        target.write_text(original_text, encoding="utf-8")

        with (
            patch.object(mod.os, "replace", side_effect=OSError("disk full")),
            pytest.raises(OSError, match="disk full"),
        ):
            mod.save_yaml(target, {"model": {"api_key": "clobbered"}})

        assert target.read_text(encoding="utf-8") == original_text
        assert list(tmp_path.glob(".real_config.yaml.*.tmp")) == []

        if hasattr(os, "symlink"):
            target.chmod(0o640)
            link = tmp_path / "config.yaml"
            try:
                link.symlink_to(target)
            except OSError:
                return
            mod.save_yaml(link, {"model": {"api_key": "updated-via-link"}})
            assert link.is_symlink()
            assert mod.load_yaml(target) == {"model": {"api_key": "updated-via-link"}}
            if os.name != "nt":
                assert stat.S_IMODE(target.stat().st_mode) == 0o640

    def test_run_cli_and_interactive_expand_tilde_config_dir_for_sibling_configs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_home = tmp_path / "home"
        _set_fake_home(monkeypatch, fake_home)
        cfg_dir = fake_home / "claw-eval-configs"
        cfg_dir.mkdir(parents=True)

        (cfg_dir / "config.yaml").write_text("model:\n  note: 主配置\n", encoding="utf-8")
        (cfg_dir / "config_multimodal.yaml").write_text(
            "model:\n  note: 多模态配置\n", encoding="utf-8"
        )

        mod = _load_script(monkeypatch, "configure_model.py", "cfg_model_tilde_dir")
        cli_args = argparse.Namespace(
            config_dir="~/claw-eval-configs",
            api_key="sk-cli-key",
            base_url="https://cli.example/v1",
            model_id="qwen-cli",
            judge_model_id="qwen-judge",
        )
        mod.run_cli(cli_args)

        main_saved = mod.load_yaml(cfg_dir / "config.yaml")
        mm_saved = mod.load_yaml(cfg_dir / "config_multimodal.yaml")
        assert main_saved["model"]["api_key"] == "sk-cli-key"
        assert main_saved["model"]["note"] == "主配置"
        assert mm_saved["model"]["api_key"] == "sk-cli-key"
        assert mm_saved["model"]["note"] == "多模态配置"

        # Also verify run_interactive expands ~ on config_dir
        inputs = iter(["y", "", "", "", "", "", ""])
        monkeypatch.setattr("builtins.input", lambda *_a, **_kw: next(inputs))
        mod.run_interactive(Path("~/claw-eval-configs"), api_key="sk-interactive-key")
        assert mod.load_yaml(cfg_dir / "config_multimodal.yaml")["model"]["api_key"] == (
            "sk-interactive-key"
        )

    def test_load_yaml_rejects_non_mapping_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_script(monkeypatch, "configure_model.py", "cfg_model_non_dict")
        bad_yaml = tmp_path / "bad.yaml"
        bad_yaml.write_text("- item1\n- item2\n", encoding="utf-8")
        with pytest.raises(ValueError, match="(must contain a mapping|Expected YAML mapping)"):
            mod.load_yaml(bad_yaml)


class TestSetupEnvIsolationEncodingAndMalformedConfigs:
    """Verify setup_env.py config forwarding, UTF-8 reads, and malformed config guards."""

    def test_forwards_resolved_config_to_helper_scripts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_home = tmp_path / "home"
        _set_fake_home(monkeypatch, fake_home)
        iso_cfg = fake_home / "iso-setup" / "openclaw.json"
        iso_cfg.parent.mkdir(parents=True)
        iso_cfg.write_text('{"gateway": {"port": 18789}}', encoding="utf-8")

        monkeypatch.setenv("OPENCLAW_CONFIG", "~/iso-setup/openclaw.json")
        setup_env = _load_script(monkeypatch, "setup_env.py", "setup_env_forward_test")

        recorded_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], check: bool = True, timeout: int = 300, env=None):
            recorded_cmds.append(cmd)
            out = "runtime: running" if cmd[:2] == ["openclaw", "gateway"] else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        with (
            patch.object(setup_env, "run", side_effect=fake_run),
            patch.object(setup_env, "_start_gateway", return_value=True),
            patch.object(setup_env, "_gateway_is_running", return_value=True),
        ):
            setup_env.setup_openclaw_config()
            setup_env.verify_installation()

        cfg_cmds = [c for c in recorded_cmds if any("configure_openclaw.py" in p for p in c)]
        chk_cmds = [c for c in recorded_cmds if any("check_openclaw_env.py" in p for p in c)]
        assert len(cfg_cmds) == 1
        assert cfg_cmds[0][-2:] == ["--config", str(iso_cfg)]
        assert len(chk_cmds) == 1
        assert chk_cmds[0][-2:] == ["--config", str(iso_cfg)]

    def test_check_mode_handles_missing_gateway_fields_null_yaml_and_mixed_case_residuals(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        fake_home = tmp_path / "home"
        _set_fake_home(monkeypatch, fake_home)
        # Seed default ~/.openclaw with nothing, while putting residuals in isolated dir
        (fake_home / ".openclaw").mkdir(parents=True)

        iso_dir = fake_home / "iso-check"
        iso_dir.mkdir(parents=True)
        (iso_dir / "workspace-ClawEval-UpperTask").mkdir()
        iso_cfg = iso_dir / "openclaw.json"
        # chatCompletions.enabled is True, yet port and auth.token are missing!
        iso_cfg.write_text(
            json.dumps(
                {
                    "note": "中文隔离检查",
                    "gateway": {
                        "auth": None,
                        "http": {"endpoints": {"chatCompletions": {"enabled": True}}},
                    },
                    "agents": {
                        "list": [
                            None,
                            {"id": None},
                            {"id": "ClawEval-UpperTask"},
                            {"id": "main"},
                        ]
                    },
                    "mcp": {"servers": {"CE-MOCK-Upper": {"command": "python"}}},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        claw_eval_dir = tmp_path / "claw-eval"
        tasks_dir = claw_eval_dir / "tasks" / "T001"
        tasks_dir.mkdir(parents=True)
        (claw_eval_dir / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        (tasks_dir / "task.yaml").write_text("task_id: T001\n", encoding="utf-8")
        # Null role section in config.yaml previously raised AttributeError
        (claw_eval_dir / "config.yaml").write_text(
            "# 中文注释\nmodel: null\njudge:\n  api_key: k\n  base_url: u\n  model_id: m\n",
            encoding="utf-8",
        )

        monkeypatch.delenv("MODEL_API_KEY", raising=False)
        monkeypatch.delenv("MODEL_BASE_URL", raising=False)
        monkeypatch.delenv("MODEL_ID", raising=False)
        setup_env = _load_script(monkeypatch, "setup_env.py", "setup_env_check_malformed")
        monkeypatch.setattr(setup_env, "CLAW_EVAL_DIR", claw_eval_dir)
        monkeypatch.setattr(setup_env, "CLAW_EVAL_TASKS_DIR", claw_eval_dir / "tasks")

        with (
            patch.object(setup_env, "check_prerequisites", return_value=([], [])),
            patch.object(setup_env, "_scan_missing_fixtures", return_value={}),
            patch("importlib.import_module", return_value=MagicMock()),
            patch("shutil.which", return_value="/usr/bin/fake"),
            patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""),
            ),
            pytest.raises(SystemExit) as exc_info,
        ):
            setup_env.run_check_mode(config_path="~/iso-check/openclaw.json")

        assert exc_info.value.code == 1
        out = capsys.readouterr().out
        assert "openclaw config well-formed" not in out
        assert "openclaw.json missing gateway.port" in out
        assert "openclaw.json missing gateway.auth.token" in out
        assert "model config missing:" in out
        assert "ClawEval-UpperTask" in out
        assert "CE-MOCK-Upper" in out
        assert "Residual workspace dirs: 1 found" in out

    def test_check_mode_catches_invalid_utf8_in_openclaw_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        bad_cfg = tmp_path / "openclaw.json"
        bad_cfg.write_bytes(b"\xff\xfeinvalid-utf8")

        setup_env = _load_script(monkeypatch, "setup_env.py", "setup_env_bad_utf8")
        with (
            patch.object(setup_env, "check_prerequisites", return_value=([], [])),
            patch.object(setup_env, "_scan_missing_fixtures", return_value={}),
            patch("importlib.import_module", return_value=MagicMock()),
            patch("shutil.which", return_value="/usr/bin/fake"),
            patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""),
            ),
            pytest.raises(SystemExit) as exc_info,
        ):
            setup_env.run_check_mode(config_path=bad_cfg)

        assert exc_info.value.code == 1
        assert "openclaw config unreadable:" in capsys.readouterr().out

    def test_scan_missing_fixtures_handles_utf8_and_non_dict_task_yaml(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tasks_dir = tmp_path / "tasks"
        good_task = tasks_dir / "T_utf8"
        list_task = tasks_dir / "T_list"
        empty_task = tasks_dir / "T_empty"
        bad_env_task = tasks_dir / "T_bad_env"
        for d in (good_task, list_task, empty_task, bad_env_task):
            d.mkdir(parents=True)

        good_yaml = good_task / "task.yaml"
        good_yaml.write_text(
            "task_id: T_utf8\n"
            "title: 中文多模态任务 🎯\n"
            "environment:\n"
            "  fixtures:\n"
            "    - fixtures/missing_中文.png\n",
            encoding="utf-8",
        )
        (list_task / "task.yaml").write_text("- not-a-mapping\n", encoding="utf-8")
        (empty_task / "task.yaml").write_text("", encoding="utf-8")
        (bad_env_task / "task.yaml").write_text(
            "task_id: T_bad_env\nenvironment: invalid-scalar\n",
            encoding="utf-8",
        )

        setup_env = _load_script(monkeypatch, "setup_env.py", "setup_env_fixture_scan")
        monkeypatch.setattr(setup_env, "CLAW_EVAL_TASKS_DIR", tasks_dir)
        monkeypatch.setattr(setup_env, "_venv_python", lambda: Path(sys.executable))

        missing = setup_env._scan_missing_fixtures()
        assert missing == {str(good_yaml): ["fixtures/missing_中文.png"]}


class TestPromptTaskIsolationAndUtf8:
    """Verify prompt_task.py expands ~, reads UTF-8 config, and uses isolated state dir."""

    def test_send_prompt_reads_utf8_tilde_config_and_isolated_sessions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_home = tmp_path / "home"
        _set_fake_home(monkeypatch, fake_home)

        # Default ~/.openclaw has a distractor session that must NOT be picked
        default_sessions = (
            fake_home / ".openclaw" / "agents" / "claweval-t001" / "sessions"
        )
        default_sessions.mkdir(parents=True)
        (default_sessions / "wrong.jsonl").write_text("{}", encoding="utf-8")

        iso_dir = fake_home / "iso-prompt"
        iso_sessions = iso_dir / "agents" / "claweval-t001" / "sessions"
        iso_sessions.mkdir(parents=True)
        # Pre-existing stale session must NOT be returned as fresh evidence
        (iso_sessions / "stale.jsonl").write_text('{"type":"message"}\n', encoding="utf-8")
        expected_session = iso_sessions / "isolated-session.jsonl"
        (iso_sessions / "ignored.trajectory.jsonl").write_text("{}", encoding="utf-8")

        iso_cfg = iso_dir / "openclaw.json"
        iso_cfg.write_text(
            json.dumps(
                {
                    "note": "中文网关配置",
                    "gateway": {"port": 19876, "auth": {"token": "tok-123"}},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        monkeypatch.setenv("OPENCLAW_CONFIG", "~/iso-prompt/openclaw.json")
        mod = _load_script(monkeypatch, "prompt_task.py", "prompt_task_send_test")

        ok_resp = MagicMock()
        ok_resp.raise_for_status.return_value = None

        def _fake_post(*_args, **_kwargs):
            expected_session.write_text('{"type":"message"}\n', encoding="utf-8")
            return ok_resp

        with patch("httpx.post", side_effect=_fake_post) as mock_post:
            found = mod._send_prompt("查看邮件", "ClawEval-T001", 30)

        assert found == str(expected_session)
        mock_post.assert_called_once()
        assert "19876" in mock_post.call_args.args[0]

    def test_main_forwards_resolved_config_to_configure_tools_and_gateway_helpers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_home = tmp_path / "home"
        _set_fake_home(monkeypatch, fake_home)

        iso_cfg = fake_home / "cli-prompt" / "openclaw.json"
        iso_cfg.parent.mkdir(parents=True)
        iso_cfg.write_text(
            json.dumps({"gateway": {"port": 18789, "auth": {"token": "t"}}}),
            encoding="utf-8",
        )

        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T999_iso\n", encoding="utf-8")

        # Provide lightweight stub modules for claw_eval sandbox imports
        fake_claw_eval = types.ModuleType("claw_eval")
        fake_cfg_mod = types.ModuleType("claw_eval.config")
        fake_cfg_mod.SandboxConfig = lambda image=None: MagicMock(image=image)
        fake_models_mod = types.ModuleType("claw_eval.models")
        fake_task_mod = types.ModuleType("claw_eval.models.task")
        fake_task_mod.TaskDefinition = MagicMock(
            from_yaml=MagicMock(return_value=MagicMock(sandbox_files=[]))
        )
        fake_runner_pkg = types.ModuleType("claw_eval.runner")
        fake_sb_mod = types.ModuleType("claw_eval.runner.sandbox_runner")
        fake_handle = MagicMock(sandbox_url="http://127.0.0.1:19080", run_id="r1")
        fake_runner_inst = MagicMock(
            start_container=MagicMock(return_value=fake_handle),
            inject_files=MagicMock(return_value=0),
        )
        fake_sb_mod.SandboxRunner = MagicMock(return_value=fake_runner_inst)

        for name, stub in {
            "claw_eval": fake_claw_eval,
            "claw_eval.config": fake_cfg_mod,
            "claw_eval.models": fake_models_mod,
            "claw_eval.models.task": fake_task_mod,
            "claw_eval.runner": fake_runner_pkg,
            "claw_eval.runner.sandbox_runner": fake_sb_mod,
        }.items():
            monkeypatch.setitem(sys.modules, name, stub)

        mod = _load_script(monkeypatch, "prompt_task.py", "prompt_task_main_test")
        fake_ctx = MagicMock()

        with (
            patch.object(
                sys,
                "argv",
                [
                    "prompt_task.py",
                    str(task_yaml),
                    "--config",
                    "~/cli-prompt/openclaw.json",
                ],
            ),
            patch.object(mod, "check_gateway", return_value=18789) as mock_check_gw,
            patch.object(
                mod,
                "configure_tools",
                return_value=("claweval-t999_iso", MagicMock(), fake_ctx),
            ) as mock_cfg_tools,
            patch.object(mod, "cleanup_mock_services"),
            patch.object(mod, "reset_services"),
            patch.object(mod, "start_mock_services"),
            patch.object(mod, "restart_gateway", return_value=True) as mock_restart_gw,
            patch.object(mod, "_send_prompt", return_value="fake.jsonl") as mock_send,
            patch.object(mod, "_parse_assistant_response", return_value="OK"),
            patch.object(mod, "cleanup_config") as mock_cleanup_cfg,
            pytest.raises(SystemExit) as exc_info,
        ):
            mod.main()

        assert exc_info.value.code == 0
        expected_cfg_str = str(iso_cfg)
        mock_check_gw.assert_called_once_with(expected_cfg_str)
        mock_cfg_tools.assert_called_once_with(
            str(task_yaml),
            sandbox_url="http://127.0.0.1:19080",
            config_path=expected_cfg_str,
        )
        mock_restart_gw.assert_called_once_with(expected_cfg_str, 18789)
        mock_send.assert_called_once_with(
            mod.DEFAULT_PROMPT,
            "claweval-t999_iso",
            mod.DEFAULT_TIMEOUT,
            config_path=iso_cfg,
        )
        mock_cleanup_cfg.assert_called_once_with(
            context=fake_ctx,
            config_path=expected_cfg_str,
        )
