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

"""Regression tests for updating model configuration without discarding settings."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "configure_model.py"


def load_configure_model() -> ModuleType:
    spec = importlib.util.spec_from_file_location("configure_model", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_deeply_nested_yaml_reports_clean_config_error(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    original = "a: " + ("[" * 5000) + ("]" * 5000)
    config_path.write_text(original, encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--config-dir",
            str(tmp_path),
            "--api-key",
            "sk-test",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )

    assert result.returncode == 1
    assert "Error: Failed to read YAML config" in result.stderr
    assert "YAML nesting is too deep" in result.stderr
    assert "Traceback" not in result.stderr
    assert config_path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    "number",
    ["0.1234567890123456789", "9007199254740993.0", "1.0e-400", "1.0e+400"],
)
def test_model_update_keeps_float_literals(tmp_path: Path, number: str) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        f"model: &role {{temperature: {number}, model_id: old}}\n"
        "judge: {<<: *role, enabled: false}\n"
        f"defaults: {{weights: [{number}, '{number}']}}\n",
        encoding="utf-8",
    )
    command = [
        sys.executable,
        str(SCRIPT_PATH),
        "--config-dir",
        str(tmp_path),
        "--api-key",
        "fixture",
        "--model-id",
        "updated",
    ]
    subprocess.run(command, check=True, timeout=30)
    saved = config.read_text(encoding="utf-8")
    data = yaml.safe_load(saved)
    assert data["model"]["model_id"] == "updated"
    assert data["judge"]["enabled"] is False
    value, label = data["defaults"]["weights"]
    assert isinstance(value, float)
    assert label == number
    # Loading both versions as Python floats would hide precision loss.
    literals = yaml.load(saved, Loader=yaml.BaseLoader)
    assert literals["model"]["temperature"] == number
    assert literals["judge"]["temperature"] == number
    assert literals["defaults"]["weights"][0] == number
    subprocess.run(command, check=True, timeout=30)
    assert config.read_text(encoding="utf-8") == saved


@pytest.mark.parametrize("keys", ["1.0: a, 1: b", ".nan: a, .NaN: b"])
def test_float_keys_keep_numeric_identity_without_global_hooks(
    tmp_path: Path, keys: str
) -> None:
    constructors = yaml.SafeLoader.yaml_constructors.copy()
    representers = yaml.SafeDumper.yaml_representers.copy()
    module = load_configure_model()
    config = tmp_path / "config.yaml"
    config.write_text(f"weights: {{{keys}}}\n", encoding="utf-8")
    with pytest.raises(module.ConfigFileError, match="duplicate key"):
        module.load_yaml(config)
    assert yaml.SafeLoader.yaml_constructors == constructors
    assert yaml.SafeDumper.yaml_representers == representers


def test_update_preserves_unrelated_settings_in_each_role(tmp_path: Path) -> None:
    module = load_configure_model()
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "model:\n"
        "  api_key: old-model-key\n"
        "  base_url: https://old-model.example/v1\n"
        "  model_id: old-model\n"
        "  input_modalities: [text, audio]\n"
        "  temperature: 0.25\n"
        "judge:\n"
        "  api_key: old-judge-key\n"
        "  base_url: https://old-judge.example/v1\n"
        "  model_id: old-judge\n"
        "  enabled: false\n"
        "  timeout: 90\n"
        "user_agent_model:\n"
        "  api_key: old-agent-key\n"
        "  base_url: https://old-agent.example/v1\n"
        "  model_id: old-agent\n"
        "  temperature: 0.8\n",
        encoding="utf-8",
    )

    module.update_config_file(
        config_path,
        {
            "api_key": "new-model-key",
            "base_url": "https://model.example/v1",
            "model_id": "model-v2",
        },
        {
            "api_key": "new-judge-key",
            "base_url": "https://judge.example/v1",
            "model_id": "judge-v2",
        },
        {
            "api_key": "new-agent-key",
            "base_url": "https://agent.example/v1",
            "model_id": "agent-v2",
        },
    )

    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["model"] == {
        "api_key": "new-model-key",
        "base_url": "https://model.example/v1",
        "model_id": "model-v2",
        "input_modalities": ["text", "audio"],
        "temperature": 0.25,
    }
    assert saved["judge"] == {
        "api_key": "new-judge-key",
        "base_url": "https://judge.example/v1",
        "model_id": "judge-v2",
        "enabled": False,
        "timeout": 90,
    }
    assert saved["user_agent_model"] == {
        "api_key": "new-agent-key",
        "base_url": "https://agent.example/v1",
        "model_id": "agent-v2",
        "temperature": 0.8,
    }


def test_new_config_keeps_default_roles_and_modalities(tmp_path: Path) -> None:
    module = load_configure_model()
    config_path = tmp_path / "config.yaml"

    module.update_config_file(
        config_path,
        {
            "api_key": "model-key",
            "base_url": "https://model.example/v1",
            "model_id": "model-v1",
        },
        {
            "api_key": "judge-key",
            "base_url": "https://judge.example/v1",
            "model_id": "judge-v1",
        },
        {
            "api_key": "agent-key",
            "base_url": "https://agent.example/v1",
            "model_id": "agent-v1",
        },
    )

    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["model"]["input_modalities"] == ["text", "image"]
    assert saved["judge"]["enabled"] is True
    assert saved["user_agent_model"]["api_key"] == "agent-key"


@pytest.mark.parametrize("configure_user_agent", [False, True])
def test_yaml_aliases_keep_role_updates_independent(
    tmp_path: Path, configure_user_agent: bool
) -> None:
    module = load_configure_model()
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "model: &role\n"
        "  api_key: original-key\n"
        "  base_url: https://original.example/v1\n"
        "  model_id: original-model\n"
        "  input_modalities: [text, audio]\n"
        "  enabled: false\n"
        "  temperature: 0.25\n"
        "judge: *role\n"
        "user_agent_model: *role\n",
        encoding="utf-8",
    )
    loaded = module.load_yaml(config_path)
    assert loaded["model"] is loaded["judge"] is loaded["user_agent_model"]
    original = dict(loaded["model"])
    updates = {
        role: {
            "api_key": f"{role}-key",
            "base_url": f"https://{role}.example/v1",
            "model_id": f"{role}-model",
        }
        for role in ("model", "judge", "user_agent_model")
    }

    module.update_config_file(
        config_path,
        updates["model"],
        updates["judge"],
        updates["user_agent_model"] if configure_user_agent else None,
    )

    saved = module.load_yaml(config_path)
    assert saved["model"] == original | updates["model"]
    assert saved["judge"] == original | updates["judge"]
    assert saved["user_agent_model"] == (
        original | updates["user_agent_model"] if configure_user_agent else original
    )


@pytest.mark.parametrize("blank_home", ["", "   "])
def test_configure_model_rejects_unavailable_home_without_writing_cwd_or_root(
    tmp_path: Path, blank_home: str
) -> None:
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    env = os.environ.copy()
    env.update({"HOME": blank_home, "USERPROFILE": blank_home, "HOMEPATH": blank_home, "HOMEDRIVE": ""})
    res = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--config-dir", "~/claw-eval", "--api-key", "sk-test"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, cwd=workdir, timeout=30,
    )
    assert res.returncode == 1
    assert "Cannot expand home directory" in res.stderr
    assert "Traceback" not in res.stderr
    assert list(workdir.iterdir()) == []


def test_configure_model_rejects_nul_and_regular_file_config_dir_and_keeps_dot_tilde(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = load_configure_model()
    for argv, expected in (
        (["configure_model.py", "--config-dir", "bad\x00dir", "--api-key", "sk-test"], "NUL bytes"),
        (["configure_model.py", "--config-dir", str(tmp_path / "not_a_dir.yaml")], "is not a directory"),
    ):
        (tmp_path / "not_a_dir.yaml").write_text("model: {}\n", encoding="utf-8")
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc:
            module.main()
        assert exc.value.code == 1
        assert expected in capsys.readouterr().err

    spaced = str(tmp_path / "dir ")
    assert str(module._expand_path(spaced, label="--config-dir")) == spaced

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(
        sys, "argv", ["configure_model.py", "--config-dir", "./~/claw-eval", "--api-key", "sk-local"]
    )
    module.main()
    local_cfg = tmp_path / "~" / "claw-eval" / "config.yaml"
    assert yaml.safe_load(local_cfg.read_text(encoding="utf-8"))["model"]["api_key"] == "sk-local"
    assert not (fake_home / "claw-eval").exists()
