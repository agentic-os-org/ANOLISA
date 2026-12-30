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

"""Shared task and config YAML loaders reject duplicate mapping keys."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import _common  # noqa: E402


def test_load_task_yaml_rejects_duplicate_keys(tmp_path: Path) -> None:
    manifest = tmp_path / "task.yaml"
    manifest.write_text(
        "task_id: T001\ntask_id: T002\nservices: []\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="Duplicate key 'task_id'") as exc_info:
        _common.load_task_yaml(str(manifest))
    assert str(manifest) in str(exc_info.value)


def test_load_config_rejects_duplicate_keys(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        "judge:\n  model_id: first\n  model_id: second\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="Duplicate key 'model_id'"):
        _common.load_config(str(config))


def test_load_task_yaml_rejects_duplicate_nested_keys(tmp_path: Path) -> None:
    manifest = tmp_path / "task.yaml"
    manifest.write_text(
        "task_id: T001\nprompt: {text: old, text: new}\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="Duplicate key 'text'"):
        _common.load_task_yaml(str(manifest))


def test_load_task_yaml_preserves_merge_overrides(tmp_path: Path) -> None:
    manifest = tmp_path / "task.yaml"
    manifest.write_text(
        "base: &base\n  text: inherited\n"
        "task_id: T001\n"
        "prompt: {<<: *base, text: explicit}\n",
        encoding="utf-8",
    )

    task = _common.load_task_yaml(str(manifest))
    assert task["prompt"]["text"] == "explicit"
