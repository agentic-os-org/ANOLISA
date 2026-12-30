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

"""Regression tests for batch selector and option validation in run_task_compare.py."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import run_task_compare


@pytest.mark.parametrize("mode", ["both", "native"])
def test_tasks_file_is_rejected_when_native_mode_is_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    tasks_file = tmp_path / "tasks.txt"
    tasks_file.write_text("T001\n", encoding="utf-8")
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_task_compare.py", "--batch", "--mode", mode, "--tasks-file", str(tasks_file)],
    )
    with pytest.raises(SystemExit) as exc:
        run_task_compare.main()
    assert exc.value.code == 1
    assert "--tasks-file" in capsys.readouterr().err
    run.assert_not_called()


def test_tasks_file_runs_under_ce_runner_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks_file = tmp_path / "tasks.txt"
    tasks_file.write_text("T001\n", encoding="utf-8")
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_task_compare.py", "--batch", "--mode", "ce-runner", "--tasks-file", str(tasks_file)],
    )
    run_task_compare.main()
    assert run.call_count == 1
    cmd = run.call_args.args[0]
    assert cmd[:2] == ["ce-runner", "batch"]
    assert cmd[cmd.index("--tasks-file") + 1] == str(tasks_file)


def test_relative_tasks_file_keeps_callers_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = tmp_path / "runner"
    runner.mkdir()
    (runner / "tasks.txt").write_text("T002\n", encoding="utf-8")
    (tmp_path / "tasks.txt").write_text("T001\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run_task_compare, "REPO_ROOT", runner)
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["compare", "--batch", "--mode", "ce-runner", "--tasks-file", "tasks.txt"],
    )

    run_task_compare.main()

    cmd = run.call_args.args[0]
    selected = Path(run.call_args.kwargs["cwd"]) / cmd[cmd.index("--tasks-file") + 1]
    assert selected.read_text(encoding="utf-8") == "T001\n"


def test_run_native_batch_direct_call_rejects_tasks_file(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ValueError, match="--tasks-file"):
        run_task_compare.run_native_batch([], tasks_file="tasks.txt")
    run.assert_not_called()


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--filter", "email", "--range", "1-5"],
        ["--tag", "general", "--range", "1-5"],
        ["--filter", "email", "--tag", "general"],
        ["--tasks", "T001", "--tag", "general"],
        ["--tasks", "T001", "--filter", "T0"],
        ["--mode", "ce-runner", "--tasks-file", "tasks.txt", "--filter", "email"],
    ],
)
def test_conflicting_batch_selectors_launch_neither_backend(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], extra_args: list[str]
) -> None:
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["run_task_compare.py", "--batch", *extra_args])
    with pytest.raises(SystemExit) as exc:
        run_task_compare.main()
    assert exc.value.code == 1
    assert "selectors" in capsys.readouterr().err
    run.assert_not_called()


@pytest.mark.parametrize(
    "selection",
    [
        ["--batch", "--tag", "general"],
        ["--tasks", "T002"],
        ["--tasks-file", "selected.txt"],
        ["--range", "1-2"],
        ["--prefix", "T"],
        ["--tag", "general"],
        ["--filter", "mail"],
    ],
)
def test_single_task_cannot_be_ignored_or_override_a_batch_selector(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    selection: list[str],
) -> None:
    task = tmp_path / "T001"
    task.mkdir()
    (task / "task.yaml").write_text("task_id: T001\n", encoding="utf-8")
    monkeypatch.setattr(run_task_compare, "TASKS_DIR", tmp_path)
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["run_task_compare.py", "T001", *selection])

    with pytest.raises(SystemExit) as exc:
        run_task_compare.main()

    run.assert_not_called()
    assert exc.value.code == 2
    assert "--batch" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--parallel", "0"),
        ("--parallel", "-2"),
        ("--timeout", "0"),
        ("--timeout", "-10"),
    ],
)
def test_non_positive_parallel_and_timeout_are_rejected(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flag: str, value: str
) -> None:
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["run_task_compare.py", "--batch", "--tag", "general", flag, value],
    )
    with pytest.raises(SystemExit) as exc:
        run_task_compare.main()
    assert exc.value.code == 1
    assert flag in capsys.readouterr().err
    run.assert_not_called()


def test_single_mode_missing_tasks_dir_exits_cleanly_without_filenotfound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(run_task_compare, "TASKS_DIR", tmp_path / "nonexistent_tasks")
    monkeypatch.setattr(sys, "argv", ["run_task_compare.py", "T001_missing"])
    with pytest.raises(SystemExit) as exc:
        run_task_compare.main()
    assert exc.value.code == 1
    assert "Task not found: T001_missing" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["--batch", "--tag", "general", "--config", ""],
        ["--batch", "--tag", "general", "--config", "   "],
        ["--batch", "--tag", "general", "--config", "bad\x00.yaml"],
        ["--batch", "--tag", "general", "--sandbox-image", "   "],
        ["--batch", "--mode", "ce-runner", "--tasks-file", ""],
        ["--batch", "--mode", "ce-runner", "--tasks-file", "   "],
        ["--batch", "--mode", "ce-runner", "--tasks-file", "bad\x00.txt"],
        ["--batch", "--prefix", "T", "--filter", ""], ["--batch", "--filter", "   "],
        ["--batch", "--tag", "   "], ["--batch", "--prefix", "   "],
        ["--batch", "--range", "   "], ["--batch", "--tasks", "   "],
        ["--batch", "--tasks", "../escape"],
    ],
)
def test_invalid_path_and_selector_values_launch_neither_backend(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["run_task_compare.py", *argv])
    with pytest.raises(SystemExit) as exc:
        run_task_compare.main()
    assert exc.value.code == 1
    run.assert_not_called()


def test_config_tilde_expansion_literal_dot_tilde_and_unavailable_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(tmp_path)
    assert run_task_compare._resolve_config("~/cfg.yaml") == str((home / "cfg.yaml").resolve())
    assert run_task_compare._resolve_config("./~/cfg.yaml") == str((tmp_path / "~" / "cfg.yaml").resolve())
    assert run_task_compare._validate_file_path("  spaced/tasks.txt  ", label="--tasks-file") == str(
        Path("  spaced/tasks.txt  ")
    )
    with pytest.raises(ValueError, match="not a directory"):
        run_task_compare._resolve_config(str(tmp_path))
    monkeypatch.setenv("HOME", "   ")
    monkeypatch.setenv("USERPROFILE", "   ")
    with pytest.raises(ValueError, match="home directory"):
        run_task_compare._resolve_config("~/cfg.yaml")


@pytest.mark.parametrize("bad_task", ["", "   ", ".", "..", "../outside", "T001\x00"])
def test_find_task_dir_rejects_traversal_and_invalid_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_task: str
) -> None:
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "task.yaml").write_text("task_id: outside\n", encoding="utf-8")
    (tmp_path / "tasks").mkdir()
    monkeypatch.setattr(run_task_compare, "TASKS_DIR", tmp_path / "tasks")
    with pytest.raises(ValueError):
        run_task_compare.find_task_dir(bad_task)


def test_validate_file_path_rejects_non_directory_ancestors_and_keeps_valid_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "pyproject.toml"
    blocker.write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    for bad in (
        "pyproject.toml/out.json",
        "pyproject.toml/nested/out.json",
        str(blocker / "out.json"),
    ):
        with pytest.raises(ValueError, match="non-directory parent"):
            run_task_compare._validate_file_path(bad, label="--report")

    assert run_task_compare._validate_file_path(str(blocker), label="--config") == str(blocker)
    assert run_task_compare._validate_file_path("new_dir/out.json", label="--report") == str(
        Path("new_dir/out.json")
    )
