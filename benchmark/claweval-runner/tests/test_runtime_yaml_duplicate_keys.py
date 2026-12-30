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

from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from ce_runner import mcp_mock_services, mcp_sandbox_tools, session_trace_converter
from ce_runner.yaml_validation import load_yaml_unique as load_runtime_yaml
from scripts.yaml_validation import load_yaml_unique as load_script_yaml


@pytest.fixture(params=[load_runtime_yaml, load_script_yaml], ids=["runtime", "script"])
def load_yaml(request: pytest.FixtureRequest) -> Callable[[str], object]:
    return request.param


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("a: !!bool maybe\n", "invalid YAML scalar"),
        ("a: " + "[" * 2000 + "0" + "]" * 2000, "nested too deeply"),
        ("1: value\n", "mapping keys must be strings"),
        ("a: {<<: {x: 1}, <<: {y: 2}}", "duplicate merge key"),
        ("a: &self [*self]\n", "recursive alias"),
        ("a: &self {b: *self}\n", "recursive alias"),
        ("a: &self {<<: *self}\n", "recursive alias"),
    ],
)
def test_load_yaml_rejects_invalid_input(
    load_yaml: Callable[[str], object], text: str, error: str
) -> None:
    with pytest.raises(yaml.YAMLError, match=error):
        load_yaml(text)


def test_load_yaml_preserves_nonrecursive_aliases_and_merge_order(
    load_yaml: Callable[[str], object],
) -> None:
    data = load_yaml(
        "a: &a {x: first, y: old}\n"
        "b: &b {x: second, z: keep}\n"
        'c: {<<: [*a, *b], y: new, "<<": quoted}\n'
        "d: [*b, *b]\n"
    )
    assert data == {
        "a": {"x": "first", "y": "old"},
        "b": {"x": "second", "z": "keep"},
        "c": {"x": "first", "y": "new", "z": "keep", "<<": "quoted"},
        "d": [{"x": "second", "z": "keep"}, {"x": "second", "z": "keep"}],
    }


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
