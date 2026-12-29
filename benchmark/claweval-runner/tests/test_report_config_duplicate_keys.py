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

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from report_configuration import resolve_report_configuration


def test_report_config_allows_chained_merge_overrides(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        "base: &base\n  trace_dir: old\n"
        "mid: &mid\n  <<: *base\n  trace_dir: new\n"
        "defaults:\n  <<: *mid\n",
        encoding="utf-8",
    )
    resolved = resolve_report_configuration(config_path=str(config), repository_dir=tmp_path)
    assert resolved["trace_dir"].endswith("new")


def test_report_config_rejects_duplicate_keys_in_merge_source(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        "defaults: {<<: {trace_dir: old, trace_dir: new}}\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Duplicate key 'trace_dir'"):
        resolve_report_configuration(config_path=str(config), repository_dir=tmp_path)


def test_report_config_rejects_duplicate_judge_keys(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        "judge:\n  base_url: https://first.example/v1\n  base_url: https://second.example/v1\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate key 'base_url'"):
        resolve_report_configuration(config_path=str(config), repository_dir=tmp_path)
