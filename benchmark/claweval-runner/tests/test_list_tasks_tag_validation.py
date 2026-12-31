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

"""Regression tests for list_tasks --tag metadata load failures."""

from __future__ import annotations

import importlib.util
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "list_tasks.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("list_tasks_tag_validation_mod", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _write_task(tasks_dir: Path, name: str, content: str) -> None:
    task_dir = tasks_dir / name
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text(content, encoding="utf-8")


def test_scan_tasks_tag_filter_skips_nested_duplicate_key(
    tmp_path: Path, capsys
) -> None:
    mod = _load_mod()
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir, "T001", "task_id: T001\ntags: [x]\n")
    _write_task(
        tasks_dir,
        "T002",
        "task_id: T002\nmetadata:\n  owner: a\n  owner: b\ntags: [x]\n",
    )

    found = mod.scan_tasks(tag_filter="x", tasks_dir=tasks_dir)

    captured = capsys.readouterr()
    assert [task["task_id"] for task in found] == ["T001"]
    assert "WARNING: cannot read tags" in captured.err
    assert "Duplicate key 'owner'" in captured.err


def test_scan_tasks_tag_filter_skips_invalid_yaml_syntax(
    tmp_path: Path, capsys
) -> None:
    mod = _load_mod()
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir, "T001", "task_id: T001\ntags: [x]\n")
    _write_task(tasks_dir, "T002", "task_id: T002\ntags: [unclosed\n")

    found = mod.scan_tasks(tag_filter="x", tasks_dir=tasks_dir)

    captured = capsys.readouterr()
    assert [task["task_id"] for task in found] == ["T001"]
    assert "WARNING: cannot read tags" in captured.err
