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

"""Test the terminal output and the values persisted by interactive configuration."""

import importlib.util
from pathlib import Path

import pytest
import yaml


@pytest.mark.parametrize("source", ["environment", "built-in"])
def test_url_defaults_are_masked_only_on_display(source, tmp_path, monkeypatch, capsys):
    path = Path(__file__).resolve().parents[1] / "scripts" / "configure_model.py"
    spec = importlib.util.spec_from_file_location("configure_model_prompts", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    default = "https://alice:private@api.example.org/v1?api_key=hidden&v=2#token=opaque"
    masked = "https://***@api.example.org/v1?api_key=***&v=2#token=***"
    override = "https://judge.example.org/v2?signature=custom"
    if source == "environment":
        monkeypatch.setenv("MODEL_BASE_URL", default)
    else:
        monkeypatch.delenv("MODEL_BASE_URL", raising=False)
        monkeypatch.setattr(mod, "_DEFAULT_BASE_URL", default)
    config = tmp_path / "config.yaml"
    config.write_text("user_agent_model: {}\n", encoding="utf-8")
    answers = iter(["", "", "", "", override, "", ""])
    prompts = []

    def answer(prompt=""):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr("builtins.input", answer)
    mod.run_interactive(tmp_path, api_key="example")
    out, err = capsys.readouterr()
    assert sum(f"Base URL [{masked}]" in prompt for prompt in prompts) == 3
    assert "https://judge.example.org/v2?signature=***" in out
    for value in ("alice", "private", "hidden", "opaque", "custom"):
        assert value not in "".join(prompts) + out + err
    saved = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert saved["model"]["base_url"] == saved["user_agent_model"]["base_url"] == default
    assert saved["judge"]["base_url"] == override
