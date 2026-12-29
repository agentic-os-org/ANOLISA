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

"""Unit tests verifying list_tasks.scan_tasks() skips symlinked entries."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import patch

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "list_tasks.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("list_tasks_symlink_mod", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_scan_tasks_skips_symlinked_dir_and_yaml(tmp_path: Path) -> None:
    mod = _load_mod()
    tasks_dir = tmp_path / "tasks"
    good = tasks_dir / "T001"
    good.mkdir(parents=True)
    (good / "task.yaml").write_text("task_id: T001\ndifficulty: easy\n", encoding="utf-8")

    sym_dir = tasks_dir / "T002"
    sym_dir.mkdir()
    (sym_dir / "task.yaml").write_text("task_id: T002\ndifficulty: easy\n", encoding="utf-8")

    sym_yaml_dir = tasks_dir / "T003"
    sym_yaml_dir.mkdir()
    sym_yaml = sym_yaml_dir / "task.yaml"
    sym_yaml.write_text("task_id: T003\ndifficulty: easy\n", encoding="utf-8")

    real_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self in (sym_dir, sym_yaml):
            return True
        return real_is_symlink(self)

    with patch.object(Path, "is_symlink", fake_is_symlink):
        found = mod.scan_tasks(tasks_dir=tasks_dir)

    assert [t["task_id"] for t in found] == ["T001"]
