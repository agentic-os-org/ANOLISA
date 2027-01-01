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

from pathlib import Path

import pytest

from ce_runner import mcp_mock_services, mcp_sandbox_tools, session_trace_converter


def _duplicate_task_yaml(tmp_path: Path) -> Path:
    task = tmp_path / "tasks" / "T001"
    task.mkdir(parents=True)
    manifest = task / "task.yaml"
    manifest.write_text(
        "task_id: T001\ntask_id: T002\nprompt: {text: hi}\n", encoding="utf-8"
    )
    return manifest


def test_session_converter_allows_chained_merge_overrides(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "T001"
    task.mkdir(parents=True)
    manifest = task / "task.yaml"
    manifest.write_text(
        "base: &base\n  text: old\n"
        "mid: &mid\n  <<: *base\n  text: new\n"
        "task_id: T001\nprompt:\n  <<: *mid\n",
        encoding="utf-8",
    )
    data = session_trace_converter.load_task_yaml(manifest)
    assert data["prompt"]["text"] == "new"


def test_session_converter_rejects_duplicate_keys_in_merge_source(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "T001"
    task.mkdir(parents=True)
    manifest = task / "task.yaml"
    manifest.write_text(
        "task_id: T001\nprompt: {<<: {text: old, text: new}}\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Duplicate key 'text'"):
        session_trace_converter.load_task_yaml(manifest)


def test_session_converter_preserves_merge_and_explicit_override(tmp_path: Path) -> None:
    task = tmp_path / "tasks" / "T001"
    task.mkdir(parents=True)
    manifest = task / "task.yaml"
    manifest.write_text(
        "base: &base\n  text: inherited\n"
        "task_id: T001\n"
        "prompt: {<<: *base, text: explicit}\n",
        encoding="utf-8",
    )
    data = session_trace_converter.load_task_yaml(manifest)
    assert data["prompt"]["text"] == "explicit"


def test_session_converter_rejects_duplicate_task_yaml_keys(tmp_path: Path) -> None:
    manifest = _duplicate_task_yaml(tmp_path)
    with pytest.raises(ValueError, match="Duplicate key 'task_id'"):
        session_trace_converter.load_task_yaml(manifest)


def test_mock_services_reject_duplicate_task_yaml_keys(tmp_path: Path) -> None:
    manifest = _duplicate_task_yaml(tmp_path)
    with pytest.raises(ValueError, match="Duplicate key 'task_id'"):
        mcp_mock_services.MockServiceManager(manifest)


def test_sandbox_tools_reject_duplicate_task_yaml_keys(tmp_path: Path) -> None:
    manifest = _duplicate_task_yaml(tmp_path)
    with pytest.raises(ValueError, match="Duplicate key 'task_id'"):
        mcp_sandbox_tools._resolve_sandbox_task_id(manifest)
