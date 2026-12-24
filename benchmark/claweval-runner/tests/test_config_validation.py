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

"""Test config extraction and validation.

Covers:
- get_judge_config / get_model_config / get_user_agent_config
- require_valid_config fail-fast protection
- load_config / is_sandbox_task helpers

Task type coverage:
- T tasks: basic model+judge config
- M tasks: + sandbox config
- C tasks: + user_agent_model config
"""

import os
import sys
from pathlib import Path
from unittest.mock import patch, mock_open
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))


class TestGetJudgeConfig:
    """Test judge config extraction."""

    def test_from_yaml_complete(self):
        """Extract complete judge config from yaml."""
        from ce_runner.run_task import get_judge_config
        
        config = {
            "judge": {
                "api_key": "sk-judge-key",
                "base_url": "https://judge.api.com",
                "model_id": "judge-model-v1"
            }
        }
        result = get_judge_config(config)
        assert result["api_key"] == "sk-judge-key"
        assert result["base_url"] == "https://judge.api.com"
        assert result["model"] == "judge-model-v1"

    def test_from_env_fallback(self):
        """Fallback to env vars when yaml missing."""
        from ce_runner.run_task import get_judge_config
        
        with patch.dict(os.environ, {
            "JUDGE_API_KEY": "env-judge-key",
            "JUDGE_BASE_URL": "https://env.judge.com",
            "JUDGE_MODEL_ID": "env-judge-model"
        }):
            result = get_judge_config({})
            assert result["api_key"] == "env-judge-key"
            assert result["base_url"] == "https://env.judge.com"
            assert result["model"] == "env-judge-model"

    def test_yaml_takes_precedence(self):
        """Yaml config takes precedence over env vars."""
        from ce_runner.run_task import get_judge_config
        
        with patch.dict(os.environ, {
            "JUDGE_API_KEY": "env-key",
            "JUDGE_BASE_URL": "https://env.com",
            "JUDGE_MODEL_ID": "env-model"
        }):
            config = {
                "judge": {
                    "api_key": "yaml-key",
                    "base_url": "https://yaml.com",
                    "model_id": "yaml-model"
                }
            }
            result = get_judge_config(config)
            assert result["api_key"] == "yaml-key"


class TestGetModelConfig:
    """Test model config extraction."""

    def test_from_yaml_complete(self):
        """Extract complete model config from yaml."""
        from ce_runner.run_task import get_model_config
        
        config = {
            "model": {
                "api_key": "sk-model-key",
                "base_url": "https://model.api.com",
                "model_id": "model-v2"
            }
        }
        result = get_model_config(config)
        assert result["api_key"] == "sk-model-key"
        assert result["base_url"] == "https://model.api.com"
        assert result["model_id"] == "model-v2"

    def test_from_env_fallback(self):
        """Fallback to env vars for model config."""
        from ce_runner.run_task import get_model_config
        
        with patch.dict(os.environ, {
            "MODEL_API_KEY": "env-model-key",
            "MODEL_BASE_URL": "https://env.model.com",
            "MODEL_ID": "env-model-id"
        }):
            result = get_model_config({})
            assert result["api_key"] == "env-model-key"


class TestGetUserAgentConfig:
    """Test user_agent config extraction (for C tasks)."""

    def test_dedicated_config(self):
        """Use user_agent_model when available."""
        from ce_runner.run_task import get_user_agent_config
        
        config = {
            "user_agent_model": {
                "api_key": "sk-ua-key",
                "base_url": "https://ua.api.com",
                "model_id": "ua-model"
            },
            "judge": {
                "api_key": "sk-judge-key",
                "base_url": "https://judge.api.com",
                "model_id": "judge-model"
            }
        }
        result = get_user_agent_config(config)
        assert result["api_key"] == "sk-ua-key"

    def test_fallback_to_judge(self):
        """Fallback to judge config when user_agent_model missing."""
        from ce_runner.run_task import get_user_agent_config
        
        config = {
            "judge": {
                "api_key": "sk-judge-key",
                "base_url": "https://judge.api.com",
                "model_id": "judge-model"
            }
        }
        result = get_user_agent_config(config)
        assert result["api_key"] == "sk-judge-key"


class TestRequireValidConfig:
    """Test fail-fast config validation."""

    def test_valid_config_passes(self):
        """Valid config should not exit."""
        from ce_runner._common import require_valid_config
        
        judge = {"api_key": "key", "base_url": "url", "model": "model"}
        model = {"api_key": "key", "base_url": "url", "model_id": "model"}
        
        # Should not raise - with env vars set
        with patch.dict('os.environ', {'JUDGE_API_KEY': 'key', 'MODEL_API_KEY': 'key'}):
            with patch('sys.exit') as mock_exit:
                require_valid_config(None, judge, model)
                mock_exit.assert_not_called()

    def test_missing_judge_api_key_exits(self):
        """Missing judge api_key should trigger sys.exit."""
        from ce_runner._common import require_valid_config
        
        judge = {"api_key": "", "base_url": "url", "model": "model"}
        model = {"api_key": "key", "base_url": "url", "model_id": "model"}
        
        with patch('sys.exit') as mock_exit:
            require_valid_config(None, judge, model)
            mock_exit.assert_called_once_with(1)

    def test_missing_model_base_url_exits(self):
        """Missing model base_url should trigger sys.exit."""
        from ce_runner._common import require_valid_config
        
        judge = {"api_key": "key", "base_url": "url", "model": "model"}
        model = {"api_key": "key", "base_url": "", "model_id": "model"}
        
        with patch('sys.exit') as mock_exit:
            require_valid_config(None, judge, model)
            mock_exit.assert_called_once_with(1)


class TestLoadConfig:
    """Test config file loading."""

    def test_load_existing_file(self, tmp_path):
        """Load config from existing yaml file."""
        from ce_runner._common import load_config
        
        config_file = tmp_path / "config.yaml"
        config_file.write_text("model:\n  api_key: test-key\n")
        
        result = load_config(str(config_file))
        assert result["model"]["api_key"] == "test-key"

    def test_load_nonexistent_file(self):
        """Return empty dict for nonexistent file."""
        from ce_runner._common import load_config
        
        result = load_config("/nonexistent/path.yaml")
        assert result == {}

    def test_load_none_path(self):
        """Return empty dict for None path."""
        from ce_runner._common import load_config
        
        result = load_config(None)
        assert result == {}


class TestIsSandboxTask:
    """Test sandbox task detection (M tasks)."""

    def test_task_with_sandbox_files(self, tmp_path):
        """Task with sandbox_files is sandbox task."""
        from ce_runner._common import is_sandbox_task
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: M001\nsandbox_files:\n  - /workspace/file.html\n")
        
        assert is_sandbox_task(str(task_yaml)) is True

    def test_task_without_sandbox_files(self, tmp_path):
        """Task without sandbox_files is not sandbox task."""
        from ce_runner._common import is_sandbox_task
        
        task_yaml = tmp_path / "task.yaml"
        task_yaml.write_text("task_id: T001\nprompt: Test\n")
        
        assert is_sandbox_task(str(task_yaml)) is False


class TestBlankAndPaddedConfigValues:
    """Whitespace-only fields must fall back and never bypass validation."""

    def test_blank_yaml_falls_back_to_trimmed_env_vars(self):
        from ce_runner.run_task import (
            get_judge_config,
            get_model_config,
            get_user_agent_config,
        )

        config = {
            "judge": {"api_key": "   ", "base_url": "\t", "model_id": " \n "},
            "model": {"api_key": "  ", "base_url": "\n", "model_id": "\t "},
            "user_agent_model": {"api_key": " ", "base_url": "  ", "model_id": ""},
        }
        env = {
            "JUDGE_API_KEY": " sk-env-judge\n",
            "JUDGE_BASE_URL": "  https://judge.example/v1  ",
            "JUDGE_MODEL_ID": "\tjudge-v1 ",
            "MODEL_API_KEY": " sk-env-model ",
            "MODEL_BASE_URL": " https://model.example/v1\n",
            "MODEL_ID": " model-v1 ",
        }
        with patch.dict(os.environ, env, clear=False):
            assert get_judge_config(config) == {
                "api_key": "sk-env-judge",
                "base_url": "https://judge.example/v1",
                "model": "judge-v1",
            }
            assert get_model_config(config) == {
                "api_key": "sk-env-model",
                "base_url": "https://model.example/v1",
                "model_id": "model-v1",
            }
            assert get_user_agent_config(config) == {
                "api_key": "sk-env-judge",
                "base_url": "https://judge.example/v1",
                "model_id": "judge-v1",
            }

    def test_blank_user_agent_fields_fall_back_to_trimmed_judge(self):
        from ce_runner.run_task import get_user_agent_config

        config = {
            "user_agent_model": {
                "api_key": "   ",
                "base_url": "  https://ua.example/v1  ",
                "model_id": "\t",
            },
            "judge": {
                "api_key": " sk-judge ",
                "base_url": "https://judge.example/v1",
                "model_id": " judge-m ",
            },
        }
        assert get_user_agent_config(config) == {
            "api_key": "sk-judge",
            "base_url": "https://ua.example/v1",
            "model_id": "judge-m",
        }

    def test_non_scalar_or_bool_yaml_values_do_not_shadow_env(self):
        from ce_runner.run_task import get_judge_config, get_model_config

        config = {
            "judge": {"api_key": True, "base_url": ["bad"], "model_id": float("nan")},
            "model": {"api_key": False, "base_url": {"bad": 1}, "model_id": True},
        }
        env = {
            "JUDGE_API_KEY": "sk-j",
            "JUDGE_BASE_URL": "https://j/v1",
            "JUDGE_MODEL_ID": "m-j",
            "MODEL_API_KEY": "sk-m",
            "MODEL_BASE_URL": "https://m/v1",
            "MODEL_ID": "m-m",
        }
        with patch.dict(os.environ, env, clear=False):
            assert get_judge_config(config) == {
                "api_key": "sk-j",
                "base_url": "https://j/v1",
                "model": "m-j",
            }
            assert get_model_config(config) == {
                "api_key": "sk-m",
                "base_url": "https://m/v1",
                "model_id": "m-m",
            }

    @pytest.mark.parametrize("bad_value", ["   ", "\t\n", True, ["x"], float("nan")])
    def test_require_valid_config_rejects_blank_or_invalid_fields(self, bad_value):
        from ce_runner._common import require_valid_config

        valid_env = {"JUDGE_API_KEY": "sk-j", "MODEL_API_KEY": "sk-m"}
        with patch.dict(os.environ, valid_env, clear=False):
            with pytest.raises(SystemExit) as exc:
                require_valid_config(
                    None,
                    {"api_key": bad_value, "base_url": "https://j/v1", "model": "j"},
                    {"api_key": "sk-m", "base_url": "https://m/v1", "model_id": "m"},
                )
            assert exc.value.code == 1

            with pytest.raises(SystemExit) as exc:
                require_valid_config(
                    None,
                    {"api_key": "sk-j", "base_url": "https://j/v1", "model": "j"},
                    {"api_key": "sk-m", "base_url": bad_value, "model_id": "m"},
                )
            assert exc.value.code == 1

    def test_require_valid_config_rejects_blank_env_keys_without_config_file(self):
        from ce_runner._common import require_valid_config

        judge = {"api_key": "sk-j", "base_url": "https://j/v1", "model": "j"}
        model = {"api_key": "sk-m", "base_url": "https://m/v1", "model_id": "m"}
        with patch.dict(
            os.environ, {"JUDGE_API_KEY": "   ", "MODEL_API_KEY": "sk-m"}, clear=False
        ):
            with pytest.raises(SystemExit) as exc:
                require_valid_config(None, judge, model)
            assert exc.value.code == 1

    def test_batch_runner_rejects_blank_credentials_before_gateway_check(
        self, tmp_path, monkeypatch
    ):
        from ce_runner import batch_runner, run_task
        from tests.test_batch_resume import _make_batch_args, _make_task_dir

        tasks_dir = tmp_path / "tasks"
        _make_task_dir(tasks_dir, "T001_demo", "T001")
        cfg_file = tmp_path / "config.yaml"
        cfg_file.write_text(
            "judge:\n  api_key: '   '\n  base_url: https://j/v1\n  model_id: j\n"
            "model:\n  api_key: sk-m\n  base_url: https://m/v1\n  model_id: m\n",
            encoding="utf-8",
        )

        gateway_called = []
        monkeypatch.setattr(
            batch_runner, "check_gateway", lambda *a, **kw: gateway_called.append(True) or 18789
        )
        for key in (
            "JUDGE_API_KEY", "JUDGE_BASE_URL", "JUDGE_MODEL_ID",
            "MODEL_API_KEY", "MODEL_BASE_URL", "MODEL_ID",
        ):
            monkeypatch.delenv(key, raising=False)

        args = _make_batch_args(tasks_dir)
        args.config = str(cfg_file)
        with pytest.raises(SystemExit) as exc:
            batch_runner.run_batch(
                args,
                get_judge_config=run_task.get_judge_config,
                get_model_config=run_task.get_model_config,
                get_user_agent_config=run_task.get_user_agent_config,
                discover_tasks=run_task.discover_tasks,
            )
        assert exc.value.code == 1
        assert gateway_called == []

    def test_batch_runner_normalizes_endpoint_configs(self):
        from ce_runner.batch_runner import _normalize_endpoint_config

        raw = {"api_key": " sk-k\n", "base_url": "  https://api/v1 ", "model": " m ", "extra": 1}
        result = _normalize_endpoint_config(raw, ("api_key", "base_url", "model"))
        assert result == {
            "api_key": "sk-k",
            "base_url": "https://api/v1",
            "model": "m",
            "extra": 1,
        }
        assert raw["api_key"] == " sk-k\n"


class TestConfigPathResolutionAndValidation:
    """--config must expand tilde and reject blank, directory, or malformed files."""

    @staticmethod
    def _set_home(monkeypatch, home: Path) -> None:
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))

    @staticmethod
    def _write_valid_config(path: Path, extra: str = "") -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "judge:\n  api_key: sk-judge\n  base_url: https://judge.example/v1\n  model_id: judge-v1\n"
            "model:\n  api_key: sk-model\n  base_url: https://model.example/v1\n  model_id: model-v1\n"
            + extra,
            encoding="utf-8",
        )

    def test_load_and_require_valid_config_expand_tilde_and_trim(self, tmp_path, monkeypatch):
        from ce_runner._common import load_config, require_valid_config, resolve_config_file_path

        self._set_home(monkeypatch, tmp_path)
        cfg_file = tmp_path / "cfg" / "eval.yaml"
        self._write_valid_config(cfg_file)

        assert Path(resolve_config_file_path("  ~/cfg/eval.yaml  ")) == cfg_file
        assert load_config("  ~/cfg/eval.yaml  ")["judge"]["api_key"] == "sk-judge"

        judge = {"api_key": "sk-judge", "base_url": "https://judge.example/v1", "model": "judge-v1"}
        model = {"api_key": "sk-model", "base_url": "https://model.example/v1", "model_id": "model-v1"}
        for key in ("JUDGE_API_KEY", "MODEL_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        require_valid_config("  ~/cfg/eval.yaml  ", judge, model)

    @pytest.mark.parametrize("bad_path", ["", "   ", "\t\n", "bad\x00.yaml"])
    def test_blank_or_nul_config_path_rejected_even_with_env_vars(self, bad_path, monkeypatch):
        from ce_runner._common import load_config, require_valid_config

        with pytest.raises(ValueError):
            load_config(bad_path)

        monkeypatch.setenv("JUDGE_API_KEY", "sk-j")
        monkeypatch.setenv("MODEL_API_KEY", "sk-m")
        judge = {"api_key": "sk-j", "base_url": "https://j/v1", "model": "j"}
        model = {"api_key": "sk-m", "base_url": "https://m/v1", "model_id": "m"}
        with pytest.raises(SystemExit) as exc:
            require_valid_config(bad_path, judge, model)
        assert exc.value.code == 1

    def test_directory_config_path_rejected_cleanly(self, tmp_path):
        from ce_runner._common import load_config, require_valid_config

        with pytest.raises(ValueError, match="directory"):
            load_config(str(tmp_path))

        judge = {"api_key": "sk-j", "base_url": "https://j/v1", "model": "j"}
        model = {"api_key": "sk-m", "base_url": "https://m/v1", "model_id": "m"}
        with pytest.raises(SystemExit) as exc:
            require_valid_config(str(tmp_path), judge, model)
        assert exc.value.code == 1

    @pytest.mark.parametrize(
        "argv",
        [
            ["ce-runner", "run", "T001", "--config", ""],
            ["ce-runner", "T001", "--config", "   "],
            ["ce-runner", "batch", "--config", ""],
            ["ce-runner", "batch", "--dry-run", "--config", " \t "],
        ],
    )
    def test_cli_rejects_blank_config_before_dispatch(self, argv, capsys):
        from ce_runner import run_task

        with (
            patch.object(sys, "argv", argv),
            patch.object(run_task, "run_single") as run_single_mock,
            patch.object(run_task.batch_runner, "run_batch") as run_batch_mock,
        ):
            with pytest.raises(SystemExit) as exc:
                run_task.main()

        assert exc.value.code == 2
        assert "--config" in capsys.readouterr().err
        run_single_mock.assert_not_called()
        run_batch_mock.assert_not_called()

    def test_cli_trims_and_expands_tilde_config_for_run_and_batch(self, tmp_path, monkeypatch):
        from ce_runner import run_task

        self._set_home(monkeypatch, tmp_path)
        expected = os.path.expanduser("~/my-config.yaml")

        with (
            patch.object(sys, "argv", ["ce-runner", "run", "T001", "--config", "  ~/my-config.yaml  "]),
            patch.object(run_task, "run_single") as run_single_mock,
        ):
            run_task.main()
        assert run_single_mock.call_args[0][0].config == expected

        with (
            patch.object(sys, "argv", ["ce-runner", "batch", "--config", "  ~/my-config.yaml  "]),
            patch.object(run_task.batch_runner, "run_batch") as run_batch_mock,
        ):
            run_task.main()
        assert run_batch_mock.call_args[0][0].config == expected

    @pytest.mark.parametrize("kind", ["blank", "dir", "bad_yaml", "list_yaml"])
    def test_run_single_exits_cleanly_on_invalid_config_before_setup(self, tmp_path, kind, capsys):
        from types import SimpleNamespace
        from ce_runner import run_task

        cases = {"blank": "   ", "dir": str(tmp_path)}
        if kind in ("bad_yaml", "list_yaml"):
            bad = tmp_path / f"{kind}.yaml"
            bad.write_text("judge: [\n" if kind == "bad_yaml" else "- item\n", encoding="utf-8")
            cases[kind] = str(bad)

        args = SimpleNamespace(task=str(tmp_path), timeout=60, config=cases[kind], trace_prefix="openclaw")
        with (
            patch.object(run_task, "check_gateway", side_effect=AssertionError("must fail fast")),
            patch.object(run_task, "make_trace_dir", side_effect=AssertionError("must fail fast")),
        ):
            with pytest.raises(SystemExit) as exc:
                run_task.run_single(args)

        assert exc.value.code == 1
        assert "[ERROR] Invalid --config file" in capsys.readouterr().out

    def test_batch_runner_handles_tilde_config_null_runner_and_invalid_config(
        self, tmp_path, monkeypatch, capsys
    ):
        from ce_runner import batch_runner, run_task
        from tests.test_batch_resume import _make_batch_args, _make_task_dir

        self._set_home(monkeypatch, tmp_path)
        tasks_dir = tmp_path / "tasks"
        _make_task_dir(tasks_dir, "T001_demo", "T001")
        for key in (
            "JUDGE_API_KEY", "JUDGE_BASE_URL", "JUDGE_MODEL_ID",
            "MODEL_API_KEY", "MODEL_BASE_URL", "MODEL_ID",
        ):
            monkeypatch.delenv(key, raising=False)

        cfg_file = tmp_path / "batch" / "config.yaml"
        self._write_valid_config(cfg_file, extra="runner: null\n")
        gateway_calls = []
        monkeypatch.setattr(
            batch_runner, "check_gateway", lambda *_a, **_kw: gateway_calls.append(True) or 0
        )

        def _invoke(cfg_value: str):
            args = _make_batch_args(tasks_dir)
            args.config = cfg_value
            with pytest.raises(SystemExit) as exc:
                batch_runner.run_batch(
                    args,
                    get_judge_config=run_task.get_judge_config,
                    get_model_config=run_task.get_model_config,
                    get_user_agent_config=run_task.get_user_agent_config,
                    discover_tasks=run_task.discover_tasks,
                )
            return exc.value.code

        assert _invoke("  ~/batch/config.yaml  ") == 1
        assert gateway_calls == [True]

        broken = tmp_path / "broken.yaml"
        broken.write_text("model: [\n", encoding="utf-8")
        gateway_calls.clear()
        for bad_cfg in ("   ", str(tmp_path), str(broken)):
            assert _invoke(bad_cfg) == 1
            assert "[ERROR] Invalid --config file" in capsys.readouterr().out
        assert gateway_calls == []
