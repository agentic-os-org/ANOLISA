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

"""Read-only config scripts must reject repeated YAML mapping keys."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_api_key
import check_judge_multimodal

DUPLICATE = """model:
  api_key: sk-hidden-secret
  api_key: sk-other-secret
  base_url: https://api.example.com/v1
  model_id: model-a
judge:
  api_key: sk-hidden-secret
  base_url: https://api.example.com/v1
  model_id: model-a
"""

MERGED = """defaults: &defaults
  base_url: https://api.example.com/v1
  model_id: model-a
model:
  <<: *defaults
  api_key: sk-hidden-secret
judge:
  <<: *defaults
  api_key: sk-other-secret
  model_id: judge-override
"""


def test_check_api_key_rejects_duplicate_keys_without_leaking_name(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(DUPLICATE, encoding="utf-8")

    with pytest.raises(yaml.YAMLError) as exc_info:
        check_api_key.collect_targets_from_config(cfg)

    message = str(exc_info.value)
    assert "duplicate key at line 3, column 3" in message
    assert "first used at line 2" in message
    assert "api_key" not in message
    assert "sk-hidden-secret" not in message

    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "check_api_key.py"), "--config", str(cfg)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "duplicate key at line 3, column 3" in result.stderr
    assert "api_key" not in result.stderr
    assert "sk-hidden-secret" not in result.stderr


def test_check_judge_multimodal_rejects_duplicate_keys_without_leaking_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(DUPLICATE, encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        check_judge_multimodal._load_config_yaml(cfg)

    assert exc_info.value.code == 1
    output = capsys.readouterr().out
    assert "duplicate key at line 3, column 3" in output
    assert "first used at line 2" in output
    assert "api_key" not in output
    assert "sk-hidden-secret" not in output


def test_anchors_aliases_and_merge_overrides_still_load(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(MERGED, encoding="utf-8")

    targets = check_api_key.collect_targets_from_config(cfg)
    assert {target["role"] for target in targets} == {"model", "judge"}
    judge = check_judge_multimodal._load_config_yaml(cfg)
    assert judge["api_key"] == "sk-other-secret"
    assert judge["model"] == "judge-override"
