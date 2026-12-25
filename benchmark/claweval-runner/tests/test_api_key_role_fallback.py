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

"""Tests for user_agent_model fallback resolution in scripts/check_api_key.py."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_api_key.py"


@pytest.fixture(scope="module")
def script_mod():
    spec = importlib.util.spec_from_file_location("test_api_key_role_fallback", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["test_api_key_role_fallback"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _write_config(tmp_path: Path, ua_section: str = "") -> Path:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "model:\n  api_key: sk-model\n  base_url: https://model.example/v1\n  model_id: model-a\n"
        "judge:\n  api_key: sk-judge\n  base_url: https://judge.example/v1\n  model_id: judge-a\n"
        + ua_section,
        encoding="utf-8",
    )
    return cfg


def test_collect_resolves_partial_user_agent_model_from_judge(script_mod, tmp_path):
    cfg = _write_config(tmp_path, "user_agent_model:\n  model_id: ua-model\n")
    targets = script_mod.collect_targets_from_config(cfg)
    assert [t["role"] for t in targets] == ["model", "judge", "user_agent_model"]
    assert targets[2] == {
        "role": "user_agent_model",
        "api_key": "sk-judge",
        "base_url": "https://judge.example/v1",
        "model_id": "ua-model",
    }


@pytest.mark.parametrize(
    "ua_section,expected",
    [
        (
            "user_agent_model:\n  api_key: sk-ua\n",
            {"api_key": "sk-ua", "base_url": "https://judge.example/v1", "model_id": "judge-a"},
        ),
        (
            "user_agent_model:\n  base_url: https://ua.example/v1\n",
            {"api_key": "sk-judge", "base_url": "https://ua.example/v1", "model_id": "judge-a"},
        ),
        (
            "user_agent_model:\n  api_key: '   '\n  base_url: https://ua.example/v1\n  model_id: ua-model\n",
            {"api_key": "sk-judge", "base_url": "https://ua.example/v1", "model_id": "ua-model"},
        ),
    ],
)
def test_collect_resolves_each_missing_user_agent_field_from_judge(
    script_mod, tmp_path, ua_section, expected
):
    targets = script_mod.collect_targets_from_config(_write_config(tmp_path, ua_section))
    ua = [t for t in targets if t["role"] == "user_agent_model"]
    assert len(ua) == 1
    assert {k: ua[0][k] for k in ("api_key", "base_url", "model_id")} == expected


def test_collect_keeps_explicit_user_agent_credentials(script_mod, tmp_path):
    cfg = _write_config(
        tmp_path,
        "user_agent_model:\n  api_key: sk-ua\n  base_url: https://ua.example/v1\n  model_id: ua-model\n",
    )
    targets = script_mod.collect_targets_from_config(cfg)
    assert [t for t in targets if t["role"] == "user_agent_model"] == [{
        "role": "user_agent_model",
        "api_key": "sk-ua",
        "base_url": "https://ua.example/v1",
        "model_id": "ua-model",
    }]
    assert next(t for t in targets if t["role"] == "judge")["model_id"] == "judge-a"


def test_collect_skips_user_agent_model_when_judge_cannot_complete_it(
    script_mod, tmp_path, monkeypatch
):
    for name in ("JUDGE_API_KEY", "JUDGE_BASE_URL", "JUDGE_MODEL_ID"):
        monkeypatch.delenv(name, raising=False)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "model:\n  api_key: sk-model\n  base_url: https://m/v1\n  model_id: m1\n"
        "judge:\n  api_key: sk-judge\n"
        "user_agent_model:\n  model_id: ua-model\n",
        encoding="utf-8",
    )
    assert [t["role"] for t in script_mod.collect_targets_from_config(cfg)] == ["model"]


def test_collect_skips_absent_user_agent_model(script_mod, tmp_path):
    assert [t["role"] for t in script_mod.collect_targets_from_config(_write_config(tmp_path))] == [
        "model", "judge"
    ]


def test_main_probes_resolved_user_agent_model(script_mod, tmp_path):
    cfg = _write_config(tmp_path, "user_agent_model:\n  model_id: ua-model\n")
    fake_result = {"ok": True, "error": "", "latency_ms": 1, "reply": "pong"}
    with patch.object(script_mod, "test_one", return_value=fake_result) as mock_test:
        rc = script_mod.main(["--config", str(cfg)])
    assert rc == 0
    assert mock_test.call_count == 3
    assert mock_test.call_args_list[2].args[0] == {
        "role": "user_agent_model",
        "api_key": "sk-judge",
        "base_url": "https://judge.example/v1",
        "model_id": "ua-model",
    }


def test_main_dedupes_blank_user_agent_fallback_with_judge(script_mod, tmp_path):
    cfg = _write_config(
        tmp_path, "user_agent_model:\n  api_key: '   '\n  base_url: '  '\n  model_id: ''\n"
    )
    fake_result = {"ok": True, "error": "", "latency_ms": 1, "reply": "pong"}
    with patch.object(script_mod, "test_one", return_value=fake_result) as mock_test:
        rc = script_mod.main(["--config", str(cfg)])
    assert rc == 0
    assert mock_test.call_count == 2
    assert mock_test.call_args_list[1].args[0]["role"] == "judge+user_agent_model"


def test_main_no_dedupe_probes_blank_user_agent_fallback(script_mod, tmp_path):
    cfg = _write_config(
        tmp_path, "user_agent_model:\n  api_key: '   '\n  base_url: '  '\n  model_id: ''\n"
    )
    fake_result = {"ok": True, "error": "", "latency_ms": 1, "reply": "pong"}
    with patch.object(script_mod, "test_one", return_value=fake_result) as mock_test:
        rc = script_mod.main(["--config", str(cfg), "--no-dedupe"])
    assert rc == 0
    assert mock_test.call_count == 3
    assert mock_test.call_args_list[2].args[0]["role"] == "user_agent_model"


def test_user_agent_model_non_string_field_returns_exit_2(script_mod, tmp_path, capsys):
    cfg = _write_config(tmp_path, "user_agent_model:\n  api_key: 12345\n  model_id: ua-model\n")
    assert script_mod.main(["--config", str(cfg)]) == 2
    assert "section 'user_agent_model' field 'api_key' must be a string" in capsys.readouterr().err

def test_collect_resolves_user_agent_model_from_judge_env(script_mod, tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "model:\n  api_key: sk-model\n  base_url: https://model.example/v1\n  model_id: model-a\n"
        "judge:\n  api_key: sk-judge\n"
        "user_agent_model:\n  model_id: ua-model\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("JUDGE_BASE_URL", "https://env.example/v1")
    monkeypatch.setenv("JUDGE_MODEL_ID", "env-judge")
    monkeypatch.setenv("JUDGE_API_KEY", "sk-env")

    targets = script_mod.collect_targets_from_config(cfg)

    assert [t["role"] for t in targets] == ["model", "user_agent_model"]
    assert targets[1] == {
        "role": "user_agent_model",
        "api_key": "sk-judge",
        "base_url": "https://env.example/v1",
        "model_id": "ua-model",
    }


def test_collect_skips_user_agent_model_when_env_cannot_complete_it(script_mod, tmp_path, monkeypatch):
    for name in ("JUDGE_API_KEY", "JUDGE_BASE_URL", "JUDGE_MODEL_ID"):
        monkeypatch.delenv(name, raising=False)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "model:\n  api_key: sk-model\n  base_url: https://model.example/v1\n  model_id: model-a\n"
        "judge:\n  api_key: sk-judge\n"
        "user_agent_model:\n  model_id: ua-model\n",
        encoding="utf-8",
    )

    assert [t["role"] for t in script_mod.collect_targets_from_config(cfg)] == ["model"]


@pytest.mark.parametrize("bad_value", ["sk\tbad", "sk bad", "sk\x00bad"])
def test_collect_rejects_control_chars_in_user_agent_model(script_mod, tmp_path, bad_value):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "model:\n  api_key: sk-model\n  base_url: https://model.example/v1\n  model_id: model-a\n"
        "judge:\n  api_key: sk-judge\n  base_url: https://judge.example/v1\n  model_id: judge-a\n"
        f"user_agent_model:\n  api_key: {json.dumps(bad_value)}\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="whitespace|control"):
        script_mod.collect_targets_from_config(cfg)
