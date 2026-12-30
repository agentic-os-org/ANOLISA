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

"""Regression tests for ClawEval preflight fixture path handling.

Covers non-regular fixture entries, unresolvable paths, whitespace-preserving
lookups, and task-root validation shared with batch discovery.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import preflight


def _write_task(task_dir: Path, content: dict) -> Path:
    task_dir.mkdir(parents=True, exist_ok=True)
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text(yaml.safe_dump(content), encoding="utf-8")
    return task_yaml


def _symlink_or_skip(
    link: Path, target: Path, *, target_is_directory: bool = False
) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


class TestNonRegularFixtures:
    def test_fifo_fixture_is_reported_missing(self, tmp_path):
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFOs unavailable")
        td = tmp_path / "tasks" / "T_FIFO"
        tyaml = _write_task(
            td, {"task_id": "T_FIFO", "sandbox_files": ["fixtures/pipe"]}
        )
        (td / "fixtures").mkdir(parents=True)
        os.mkfifo(td / "fixtures" / "pipe")
        assert preflight.find_missing_fixtures([str(td)]) == {
            str(tyaml): ["fixtures/pipe"]
        }

    def test_symlink_to_directory_is_reported_missing(self, tmp_path):
        td = tmp_path / "tasks" / "T_LINKDIR"
        tyaml = _write_task(
            td, {"task_id": "T_LINKDIR", "sandbox_files": ["fixtures/link"]}
        )
        (td / "fixtures" / "real_dir").mkdir(parents=True)
        _symlink_or_skip(
            td / "fixtures" / "link",
            td / "fixtures" / "real_dir",
            target_is_directory=True,
        )
        assert preflight.find_missing_fixtures([str(td)]) == {
            str(tyaml): ["fixtures/link"]
        }

    def test_symlink_to_regular_file_within_root_resolves(self, tmp_path):
        td = tmp_path / "tasks" / "T_LINKFILE"
        _write_task(
            td, {"task_id": "T_LINKFILE", "sandbox_files": ["fixtures/link.txt"]}
        )
        (td / "fixtures").mkdir(parents=True)
        (td / "fixtures" / "real.txt").write_bytes(b"data")
        _symlink_or_skip(td / "fixtures" / "link.txt", td / "fixtures" / "real.txt")
        assert preflight.find_missing_fixtures([str(td)]) == {}

    def test_symlink_escaping_project_root_is_reported_missing(self, tmp_path):
        outside = tmp_path / "outside.txt"
        outside.write_bytes(b"secret")
        project = tmp_path / "project"
        td = project / "tasks" / "T_ESCAPE"
        tyaml = _write_task(
            td, {"task_id": "T_ESCAPE", "sandbox_files": ["fixtures/link.txt"]}
        )
        (td / "fixtures").mkdir(parents=True)
        _symlink_or_skip(td / "fixtures" / "link.txt", outside)
        assert preflight.find_missing_fixtures([str(td)]) == {
            str(tyaml): ["fixtures/link.txt"]
        }


class TestUnresolvableFixturePaths:
    def test_resolve_runtime_error_is_treated_as_missing(self, tmp_path):
        td = tmp_path / "tasks" / "T_LOOP"
        tyaml = _write_task(
            td, {"task_id": "T_LOOP", "sandbox_files": ["fixtures/loop.bin"]}
        )
        original = Path.resolve

        def fake_resolve(self, strict=False):
            if self.name == "loop.bin":
                raise RuntimeError("Symlink loop")
            return original(self, strict=strict)

        with patch.object(Path, "resolve", fake_resolve):
            assert preflight.find_missing_fixtures([str(td)]) == {
                str(tyaml): ["fixtures/loop.bin"]
            }

    def test_resolve_value_error_is_treated_as_missing(self, tmp_path):
        td = tmp_path / "tasks" / "T_VALERR"
        tyaml = _write_task(
            td, {"task_id": "T_VALERR", "sandbox_files": ["fixtures/bad.bin"]}
        )
        original = Path.resolve

        def fake_resolve(self, strict=False):
            if self.name == "bad.bin":
                raise ValueError("embedded null byte")
            return original(self, strict=strict)

        with patch.object(Path, "resolve", fake_resolve):
            assert preflight.find_missing_fixtures([str(td)]) == {
                str(tyaml): ["fixtures/bad.bin"]
            }

    def test_resolve_project_root_handles_resolve_error(self, tmp_path):
        td = tmp_path / "tasks" / "T_ROOTERR"
        td.mkdir(parents=True)
        with patch.object(Path, "resolve", side_effect=RuntimeError("Symlink loop")):
            assert preflight._resolve_project_root(td) == td.parent

    def test_is_file_oserror_is_treated_as_missing(self, tmp_path):
        td = tmp_path / "tasks" / "T_OSERR"
        tyaml = _write_task(
            td, {"task_id": "T_OSERR", "sandbox_files": ["fixtures/data.bin"]}
        )
        with patch.object(Path, "is_file", side_effect=OSError("ELOOP")):
            assert preflight.find_missing_fixtures([str(td)]) == {
                str(tyaml): ["fixtures/data.bin"]
            }


class TestTasksDirScanValidation:
    def test_symlinked_task_dir_escaping_root_is_skipped(self, tmp_path):
        project = tmp_path / "project"
        tasks = project / "tasks"
        tasks.mkdir(parents=True)
        outside = tmp_path / "outside_task"
        _write_task(
            outside,
            {"task_id": "T_OUT", "sandbox_files": ["fixtures/missing.bin"]},
        )
        _symlink_or_skip(tasks / "T_OUT", outside, target_is_directory=True)
        assert preflight.find_missing_fixtures_in_tasks_dir(tasks) == {}

    def test_symlinked_manifest_escaping_root_is_skipped(self, tmp_path):
        project = tmp_path / "project"
        tasks = project / "tasks"
        td = tasks / "T_MANIFEST"
        td.mkdir(parents=True)
        outside_manifest = tmp_path / "outside.yaml"
        outside_manifest.write_text(
            yaml.safe_dump(
                {
                    "task_id": "T_MANIFEST",
                    "sandbox_files": ["fixtures/missing.bin"],
                }
            ),
            encoding="utf-8",
        )
        _symlink_or_skip(td / "task.yaml", outside_manifest)
        assert preflight.find_missing_fixtures_in_tasks_dir(tasks) == {}

    def test_in_root_symlinked_manifest_is_scanned(self, tmp_path):
        project = tmp_path / "project"
        tasks = project / "tasks"
        td = tasks / "T_INROOT"
        td.mkdir(parents=True)
        real_manifest = tasks / "shared.yaml"
        real_manifest.write_text(
            yaml.safe_dump(
                {
                    "task_id": "T_INROOT",
                    "sandbox_files": ["fixtures/missing.bin"],
                }
            ),
            encoding="utf-8",
        )
        _symlink_or_skip(td / "task.yaml", real_manifest)
        assert preflight.find_missing_fixtures_in_tasks_dir(tasks) == {
            str(td / "task.yaml"): ["fixtures/missing.bin"]
        }

    def test_non_file_manifest_is_skipped(self, tmp_path):
        tasks = tmp_path / "tasks"
        td = tasks / "T_DIR_MANIFEST"
        (td / "task.yaml").mkdir(parents=True)
        assert preflight.find_missing_fixtures_in_tasks_dir(tasks) == {}

    def test_glob_oserror_returns_empty_mapping(self, tmp_path):
        tasks = tmp_path / "tasks"
        tasks.mkdir()
        with patch.object(Path, "glob", side_effect=OSError("permission denied")):
            assert preflight.find_missing_fixtures_in_tasks_dir(tasks) == {}

    def test_manifest_is_file_permission_error_is_skipped(self, tmp_path):
        tasks = tmp_path / "tasks"
        td = tasks / "T_PERM"
        _write_task(td, {"task_id": "T_PERM", "sandbox_files": ["fixtures/missing.bin"]})
        with patch.object(Path, "is_file", side_effect=PermissionError("denied")):
            assert preflight.find_missing_fixtures_in_tasks_dir(tasks) == {}

    def test_in_root_task_with_missing_fixture_is_still_reported(self, tmp_path):
        tasks = tmp_path / "tasks"
        td = tasks / "T_OK"
        tyaml = _write_task(
            td, {"task_id": "T_OK", "sandbox_files": ["fixtures/missing.bin"]}
        )
        assert preflight.find_missing_fixtures_in_tasks_dir(tasks) == {
            str(tyaml): ["fixtures/missing.bin"]
        }
