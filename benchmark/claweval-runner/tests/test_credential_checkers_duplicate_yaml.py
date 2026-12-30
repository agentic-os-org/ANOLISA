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

"""Duplicate YAML keys must be rejected by both credential checkers."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

RUNNER = Path(__file__).resolve().parents[1]
SCRIPTS = RUNNER / "scripts"
sys.path.insert(0, str(SCRIPTS))

DUPLICATE = """model:
  api_key: sk-first
  base_url: https://example.test/v1
  model_id: first
model:
  api_key: sk-second
  base_url: https://example.test/v1
  model_id: second
"""

VALID = """model:
  api_key: sk-valid
  base_url: https://example.test/v1
  model_id: first
judge:
  api_key: sk-judge
  base_url: https://example.test/v1
  model_id: second
"""


def _load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _run(filename: str, config: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / filename), "--config", str(config)],
        cwd=RUNNER,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


def test_api_key_loader_rejects_duplicate_top_level_key(tmp_path: Path) -> None:
    module = _load("check_api_key_duplicate", "check_api_key.py")
    config = tmp_path / "dup.yaml"
    config.write_text(DUPLICATE, encoding="utf-8")
    with pytest.raises(yaml.YAMLError, match="duplicate key at line 5"):
        module.collect_targets_from_config(config)


def test_api_key_cli_reports_duplicate_without_traceback(tmp_path: Path) -> None:
    config = tmp_path / "dup.yaml"
    config.write_text(DUPLICATE, encoding="utf-8")
    result = _run("check_api_key.py", config)
    assert result.returncode == 2
    assert "duplicate key at line 5" in result.stderr
    assert "Traceback" not in result.stderr


def test_judge_loader_rejects_duplicate_top_level_key(tmp_path: Path) -> None:
    module = _load("check_judge_duplicate", "check_judge_multimodal.py")
    config = tmp_path / "dup.yaml"
    config.write_text(DUPLICATE, encoding="utf-8")
    with pytest.raises(SystemExit) as caught:
        module._load_config_yaml(config)
    assert caught.value.code == 1


def test_judge_cli_reports_duplicate_without_traceback(tmp_path: Path) -> None:
    config = tmp_path / "dup.yaml"
    config.write_text(DUPLICATE, encoding="utf-8")
    result = _run("check_judge_multimodal.py", config)
    assert result.returncode == 1
    assert "duplicate key at line 5" in result.stdout + result.stderr
    assert "Traceback" not in result.stdout + result.stderr


def test_both_checkers_still_accept_valid_config(tmp_path: Path) -> None:
    config = tmp_path / "valid.yaml"
    config.write_text(VALID, encoding="utf-8")
    api_module = _load("check_api_key_valid", "check_api_key.py")
    judge_module = _load("check_judge_valid", "check_judge_multimodal.py")
    targets = api_module.collect_targets_from_config(config)
    assert [target["role"] for target in targets] == ["model", "judge"]
    judge = judge_module._load_config_yaml(config)
    assert judge == {
        "model": "second",
        "base_url": "https://example.test/v1",
        "api_key": "sk-judge",
    }
