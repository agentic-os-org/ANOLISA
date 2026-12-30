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

"""Comparison and index discovery must agree on linked and non-file entries."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner.run_task import discover_tasks  # noqa: E402
from task_index_map import scan_task_index  # noqa: E402
from task_paths import is_batch_task_dir  # noqa: E402


def _make_task(base: Path, name: str) -> Path:
    directory = base / name
    directory.mkdir(parents=True)
    (directory / "task.yaml").write_text(f"task_id: {name}\n", encoding="utf-8")
    return directory


def _link(source: Path, target: Path, *, target_is_directory: bool = True) -> None:
    try:
        source.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def _layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    _make_task(tasks, "C002_ok")
    _make_task(tasks, "T001_ok")
    _make_task(tasks, "T002_ok")

    # An invalid manifest directory and escaping links must not take positions.
    (tasks / "C001_bad" / "task.yaml").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside_task = _make_task(outside, "T009_ext")
    _link(tasks / "T009_ext", outside_task)
    outside_manifest = _make_task(outside, "T008_man") / "task.yaml"
    manifest_dir = tasks / "T008_man"
    manifest_dir.mkdir()
    _link(manifest_dir / "task.yaml", outside_manifest, target_is_directory=False)
    _link(tasks / "T005_broken", tmp_path / "missing")

    # Links whose targets stay inside the task tree keep their batch positions.
    _link(tasks / "T003_link", tasks / "T001_ok")
    manifest_link = tasks / "T004_manifest_link"
    manifest_link.mkdir()
    _link(manifest_link / "task.yaml", tasks / "T001_ok" / "task.yaml", target_is_directory=False)
    return tasks, outside_task, outside_manifest


def test_batch_task_helper_rejects_non_regular_and_escaping_entries(tmp_path: Path) -> None:
    tasks, outside_task, outside_manifest = _layout(tmp_path)

    assert is_batch_task_dir(tasks / "T001_ok")
    assert is_batch_task_dir(tasks / "T003_link")
    assert is_batch_task_dir(tasks / "T004_manifest_link")
    for entry in (
        tasks / "C001_bad",
        tasks / "T005_broken",
        tasks / "T008_man",
        tasks / "T009_ext",
        tasks / "missing",
    ):
        assert not is_batch_task_dir(entry), entry
    assert outside_task.is_dir()
    assert outside_manifest.is_file()


def test_index_and_comparison_keep_the_same_linked_task_positions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import run_task_compare

    tasks, _, _ = _layout(tmp_path)
    monkeypatch.setattr(run_task_compare, "TASKS_DIR", tasks)

    expected = ["C002_ok", "T001_ok", "T002_ok", "T003_link", "T004_manifest_link"]
    assert [Path(path).name for path in discover_tasks(str(tasks))] == expected
    assert [name for _, name in scan_task_index(tasks)] == expected
    assert run_task_compare._native_prefix_range("T", "1-2") == "2-3"
    assert run_task_compare._native_prefix_range("T", "2-4") == "3-5"
    assert run_task_compare._native_prefix_range("T", None) == "2-5"


def test_single_task_lookup_ignores_escaping_links_and_bad_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import run_task_compare

    tasks, _, _ = _layout(tmp_path)
    monkeypatch.setattr(run_task_compare, "TASKS_DIR", tasks)

    for name in ("C001_bad", "T005_broken", "T008_man", "T009_ext", "missing"):
        assert run_task_compare.find_task_dir(name) is None
    assert run_task_compare.find_task_dir("T003_link") == tasks / "T003_link"
    assert run_task_compare.find_task_dir("t004_MANIFEST_link") == tasks / "T004_manifest_link"


def test_linked_task_root_keeps_batch_positions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import run_task_compare

    real = tmp_path / "real_tasks"
    real.mkdir()
    _make_task(real, "C002_ok")
    _make_task(real, "T001_ok")
    _make_task(real, "T002_ok")
    (real / "C001_bad" / "task.yaml").mkdir(parents=True)
    root_link = tmp_path / "tasks"
    _link(root_link, real)
    monkeypatch.setattr(run_task_compare, "TASKS_DIR", root_link)

    expected = ["C002_ok", "T001_ok", "T002_ok"]
    assert [Path(path).name for path in discover_tasks(str(root_link))] == expected
    assert [name for _, name in scan_task_index(root_link)] == expected
    assert run_task_compare._native_prefix_range("T", "1-2") == "2-3"
