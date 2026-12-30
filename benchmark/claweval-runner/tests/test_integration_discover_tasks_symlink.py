"""Regression test: _discover_tasks skips symlinked task dirs and task.yaml files."""

from __future__ import annotations

from pathlib import Path

import run_integration_test as rit


def test_discover_tasks_skips_symlinked_task_dir_and_yaml(
    tmp_path: Path, monkeypatch
) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()

    real_task = tasks_dir / "T001_real"
    real_task.mkdir()
    (real_task / "task.yaml").write_text("task_id: T001\n", encoding="utf-8")

    linked_dir = tasks_dir / "T002_linked_dir"
    linked_dir.mkdir()
    (linked_dir / "task.yaml").write_text("task_id: T002\n", encoding="utf-8")

    linked_yaml_dir = tasks_dir / "T003_linked_yaml"
    linked_yaml_dir.mkdir()
    linked_yaml = linked_yaml_dir / "task.yaml"
    linked_yaml.write_text("task_id: T003\n", encoding="utf-8")

    monkeypatch.setattr(rit, "CLAW_EVAL_DIR", tmp_path)

    real_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if self in (linked_dir, linked_yaml) else real_is_symlink(self),
    )

    discovered = rit._discover_tasks("T")
    assert discovered == ["T001_real"]
