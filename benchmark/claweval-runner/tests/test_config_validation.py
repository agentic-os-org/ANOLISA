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
