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

"""Regression tests for batch --tasks-dir, --tasks-file, and --tasks-string paths."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ce_runner import batch_runner, run_task
from ce_runner._common import (
    resolve_cli_path,
    resolve_task_paths_within_root,
    validate_task_dir_name,
)


def _set_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


def _make_task(root: Path, name: str) -> Path:
    task_dir = root / name
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "task.yaml").write_text(f"task_id: {name}\n", encoding="utf-8")
    return task_dir


def _expect_batch_exit(tasks_dir: str | None, *, tasks_file: str | None = None, tasks_string: str | None = None) -> int:
    args = SimpleNamespace(
        tasks_dir=tasks_dir, tasks_file=tasks_file, tasks_string=tasks_string,
        tag=None, parallel=1, config=None, timeout=60, trials=1, dry_run=True,
    )
    with (
        patch.object(batch_runner, "require_valid_config", side_effect=AssertionError),
        patch.object(batch_runner, "check_gateway", side_effect=AssertionError),
        pytest.raises(SystemExit) as exc,
    ):
        batch_runner.run_batch(args, run_task.get_judge_config, run_task.get_model_config, run_task.get_user_agent_config, run_task.discover_tasks)
    return exc.value.code


def test_path_and_task_name_validators(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_home(monkeypatch, tmp_path)
    assert resolve_cli_path(None) is None
    assert Path(resolve_cli_path("~/tasks", label="--tasks-dir")) == tmp_path / "tasks"
    assert resolve_cli_path("  literal/tasks  ", label="--tasks-dir") == "  literal/tasks  "
    for bad in ("", "   ", "\t\n", "bad\x00path", "bad\x85path", 123):
        with pytest.raises(ValueError):
            resolve_cli_path(bad, label="--tasks-dir")
    assert validate_task_dir_name("  T001zh_邮件  ") == "T001zh_邮件"
    for bad_name in ("", "  ", "\nT001", "T001\x85x", ".", "..", "../out", "..\\out", "/abs/t", "a/b", "C:T1", "C:\\T1", "T1\x00", 42):
        with pytest.raises(ValueError):
            validate_task_dir_name(bad_name)


def test_cli_and_discover_tasks_validate_and_expand_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _set_home(monkeypatch, tmp_path)
    for opt in ("--tasks-dir", "--tasks-file"):
        for bad in ("", " \t ", "bad\x00path"):
            with patch.object(sys, "argv", ["ce-runner", "batch", "--dry-run", opt, bad]), patch.object(run_task.batch_runner, "run_batch") as mock_batch, pytest.raises(SystemExit) as exc:
                run_task.main()
            assert exc.value.code == 2 and opt in capsys.readouterr().err
            mock_batch.assert_not_called()
    with patch.object(sys, "argv", ["ce-runner", "batch", "--tasks-dir", "~/my-tasks", "--tasks-file", "~/list.txt"]), patch.object(run_task.batch_runner, "run_batch") as mock_batch:
        run_task.main()
    parsed = mock_batch.call_args[0][0]
    assert parsed.tasks_dir == os.path.expanduser("~/my-tasks") and parsed.tasks_file == os.path.expanduser("~/list.txt")
    _make_task(tmp_path / "bench_tasks", "T001_demo")
    assert [Path(p).name for p in run_task.discover_tasks("~/bench_tasks")] == ["T001_demo"]
    for bad in ("", "   ", "bad\x00dir"):
        with pytest.raises(SystemExit) as exc:
            run_task.discover_tasks(bad)
        assert exc.value.code == 1


def test_tasks_file_bom_errors_and_tasks_dir_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _set_home(monkeypatch, tmp_path)
    tasks_dir = tmp_path / "bench" / "tasks"
    _make_task(tasks_dir, "T001_alpha")
    _make_task(tasks_dir, "T002zh_邮件")
    (tmp_path / "selection.txt").write_bytes("\ufeffT001_alpha\nT002zh_邮件\n".encode("utf-8"))
    with patch.object(sys, "argv", ["ce-runner", "batch", "--tasks-dir", "~/bench/tasks", "--tasks-file", "~/selection.txt", "--dry-run"]):
        run_task.main()
    out = capsys.readouterr().out
    assert "T001_alpha" in out and "T002zh_邮件" in out and "2 tasks x 1 trials = 2 runs" in out
    assert _expect_batch_exit(str(tasks_dir), tasks_file=str(tmp_path)) == 1
    assert "Tasks path is not a file" in capsys.readouterr().out
    bad_utf8 = tmp_path / "invalid.txt"
    bad_utf8.write_bytes(b"\xff\xfeT001_alpha\n")
    assert _expect_batch_exit(str(tasks_dir), tasks_file=str(bad_utf8)) == 1
    assert "Cannot read --tasks-file" in capsys.readouterr().out
    for bad in ("", "   "):
        assert _expect_batch_exit(bad, tasks_string="T001_alpha") == 1
        assert "Invalid --tasks-dir" in capsys.readouterr().out
    plain_file = tmp_path / "plain.txt"
    plain_file.write_text("x", encoding="utf-8")
    for missing in (str(tmp_path / "missing"), str(plain_file)):
        assert _expect_batch_exit(missing, tasks_string="T001_alpha") == 1
        out = capsys.readouterr().out
        assert "Tasks directory not found" in out and "Task not found: T001_alpha" not in out


@pytest.mark.parametrize("selector", ["--tasks-string", "--tasks-file"])
@pytest.mark.parametrize("escape_kind", ["parent", "absolute", "nested", "dot"])
def test_exact_selectors_reject_paths_escaping_tasks_dir(tmp_path: Path, capsys: pytest.CaptureFixture[str], selector: str, escape_kind: str) -> None:
    tasks_dir = tmp_path / "tasks"
    _make_task(tasks_dir, "T001_valid")
    outside = _make_task(tmp_path, "outside_task")
    _make_task(tasks_dir / "nested", "inner_task")
    (tasks_dir / "task.yaml").write_text("task_id: root_task\n", encoding="utf-8")
    payload = {"parent": "../outside_task", "absolute": str(outside), "nested": "nested/inner_task", "dot": "."}[escape_kind]
    if selector == "--tasks-file":
        list_file = tmp_path / "tasks.txt"
        list_file.write_text(f"T001_valid\n{payload}\n", encoding="utf-8")
        value = str(list_file)
    else:
        value = f"T001_valid,{payload}"
    with (
        patch.object(sys, "argv", ["ce-runner", "batch", "--tasks-dir", str(tasks_dir), "--dry-run", selector, value]),
        patch.object(batch_runner, "load_task_yaml", side_effect=AssertionError("must not read any task input")),
        pytest.raises(SystemExit) as exc,
    ):
        run_task.main()
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "Invalid task name" in out and "Dry run:" not in out


def _symlink_or_skip(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable in this environment: {exc}")


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("selector", ["--tasks-string", "--tasks-file"])
@pytest.mark.parametrize("escape_kind", ["task_dir", "task_yaml", "root_self", "prefix_sibling"])
def test_exact_selectors_validate_resolved_paths_before_reading_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
    selector: str,
    escape_kind: str,
) -> None:
    tasks_dir = tmp_path / "tasks"
    _make_task(tasks_dir, "T001_valid")
    target_dir = _make_task(tasks_dir, "T002_escape")
    outside_dir = _make_task(tmp_path, "outside_task")
    sibling_dir = _make_task(tmp_path / "tasks_secret", "T002_sibling")
    (tasks_dir / "task.yaml").write_text("task_id: root_task\n", encoding="utf-8")

    real_resolve = Path.resolve
    target_yaml = target_dir / "task.yaml"

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if escape_kind == "task_dir" and self == target_dir:
            return real_resolve(outside_dir, strict=strict)
        if escape_kind == "prefix_sibling" and self == target_dir:
            return real_resolve(sibling_dir, strict=strict)
        if escape_kind == "root_self" and self == target_dir:
            return real_resolve(tasks_dir, strict=strict)
        if escape_kind == "task_yaml" and self == target_yaml:
            return real_resolve(outside_dir / "task.yaml", strict=strict)
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)

    if selector == "--tasks-file":
        list_file = tmp_path / "selection.txt"
        list_file.write_text("T001_valid\nT002_escape\n", encoding="utf-8")
        value = str(list_file)
    else:
        value = "T001_valid,T002_escape"

    argv = ["ce-runner", "batch", "--tasks-dir", str(tasks_dir), selector, value]
    if dry_run:
        argv.append("--dry-run")

    with (
        patch.object(sys, "argv", argv),
        patch.object(batch_runner, "load_task_yaml", side_effect=AssertionError("must not read task.yaml")),
        patch.object(batch_runner, "require_valid_config", side_effect=AssertionError("must not validate config")),
        patch.object(batch_runner, "check_gateway", side_effect=AssertionError("must not check gateway")),
        pytest.raises(SystemExit) as exc,
    ):
        run_task.main()

    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "escapes tasks root" in out
    assert "Incomplete task selection" in out
    assert "Dry run:" not in out


def test_collect_task_inputs_validates_all_paths_before_reading_any_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks_dir = tmp_path / "tasks"
    valid_dir = _make_task(tasks_dir, "T001_valid")
    escaped_dir = _make_task(tasks_dir, "T002_escape")
    outside_dir = _make_task(tmp_path, "outside_task")

    real_resolve = Path.resolve

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if self == escaped_dir / "task.yaml":
            return real_resolve(outside_dir / "task.yaml", strict=strict)
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)

    with (
        patch.object(batch_runner, "load_task_yaml", side_effect=AssertionError("must not read any task.yaml")),
        pytest.raises(ValueError, match="Task YAML escapes tasks root"),
    ):
        batch_runner._collect_task_inputs(
            [str(valid_dir), str(escaped_dir)],
            include_graders=False,
            tasks_root=tasks_dir,
        )


def test_resolve_task_paths_within_root_checks_containment_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks_dir = tmp_path / "tasks"
    valid_dir = _make_task(tasks_dir, "T001_valid")
    outside_dir = _make_task(tmp_path, "outside_task")
    (tasks_dir / "task.yaml").write_text("task_id: root_task\n", encoding="utf-8")

    resolved_dir, resolved_yaml = resolve_task_paths_within_root(tasks_dir, valid_dir)
    assert resolved_dir == valid_dir.resolve()
    assert resolved_yaml == (valid_dir / "task.yaml").resolve()

    with pytest.raises(FileNotFoundError):
        resolve_task_paths_within_root(tasks_dir, tasks_dir / "T999_missing")

    no_yaml = tasks_dir / "T002_empty"
    no_yaml.mkdir()
    with pytest.raises(FileNotFoundError):
        resolve_task_paths_within_root(tasks_dir, no_yaml)

    with pytest.raises(ValueError, match="Task directory escapes tasks root"):
        resolve_task_paths_within_root(tasks_dir, outside_dir)

    with pytest.raises(ValueError, match="Task directory escapes tasks root"):
        resolve_task_paths_within_root(tasks_dir, tasks_dir)

    real_resolve = Path.resolve

    def loop_resolve(self: Path, strict: bool = False) -> Path:
        if self == valid_dir:
            raise OSError("Too many levels of symbolic links")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", loop_resolve)
    with pytest.raises(ValueError, match="Task directory cannot be resolved"):
        resolve_task_paths_within_root(tasks_dir, valid_dir)


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("selector", ["--tasks-string", "--tasks-file"])
@pytest.mark.parametrize("escape_kind", ["task_dir", "task_yaml", "root_self", "dangling_dir", "dangling_yaml", "loop_dir"])
def test_exact_selectors_reject_symlink_escapes_without_reading_inputs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    dry_run: bool,
    selector: str,
    escape_kind: str,
) -> None:
    tasks_dir = tmp_path / "tasks"
    _make_task(tasks_dir, "T001_valid")
    outside_dir = _make_task(tmp_path, "outside_task")
    (tasks_dir / "task.yaml").write_text("task_id: root_task\n", encoding="utf-8")

    bad_dir = tasks_dir / "T002_symlink"
    if escape_kind == "task_dir":
        _symlink_or_skip(bad_dir, outside_dir, target_is_directory=True)
    elif escape_kind == "root_self":
        _symlink_or_skip(bad_dir, tasks_dir, target_is_directory=True)
    elif escape_kind == "dangling_dir":
        _symlink_or_skip(bad_dir, tmp_path / "missing_outside", target_is_directory=True)
    elif escape_kind == "task_yaml":
        bad_dir.mkdir()
        _symlink_or_skip(bad_dir / "task.yaml", outside_dir / "task.yaml")
    elif escape_kind == "dangling_yaml":
        bad_dir.mkdir()
        _symlink_or_skip(bad_dir / "task.yaml", tmp_path / "missing_outside.yaml")
    else:
        loop_other = tasks_dir / "T002_loop_b"
        _symlink_or_skip(bad_dir, loop_other, target_is_directory=True)
        _symlink_or_skip(loop_other, bad_dir, target_is_directory=True)

    if selector == "--tasks-file":
        list_file = tmp_path / "selection.txt"
        list_file.write_text("T001_valid\nT002_symlink\n", encoding="utf-8")
        value = str(list_file)
    else:
        value = "T001_valid,T002_symlink"

    argv = ["ce-runner", "batch", "--tasks-dir", str(tasks_dir), selector, value]
    if dry_run:
        argv.append("--dry-run")

    with (
        patch.object(sys, "argv", argv),
        patch.object(batch_runner, "load_task_yaml", side_effect=AssertionError("must not read task.yaml")),
        patch.object(batch_runner, "require_valid_config", side_effect=AssertionError("must not validate config")),
        patch.object(batch_runner, "check_gateway", side_effect=AssertionError("must not check gateway")),
        pytest.raises(SystemExit) as exc,
    ):
        run_task.main()

    assert exc.value.code == 1
    out = capsys.readouterr().out
    expected_msg = "cannot be resolved" if escape_kind == "loop_dir" else "escapes tasks root"
    assert expected_msg in out
    assert "Incomplete task selection" in out
    assert "Dry run:" not in out


def test_discover_tasks_skips_resolved_escapes_without_reading_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks_dir = tmp_path / "tasks"
    valid_dir = _make_task(tasks_dir, "T001_valid")
    (valid_dir / "task.yaml").write_text("task_id: T001_valid\ntags: [general]\n", encoding="utf-8")
    dir_escape = _make_task(tasks_dir, "T002_dir_escape")
    yaml_escape = _make_task(tasks_dir, "T003_yaml_escape")
    outside_dir = _make_task(tmp_path, "outside_task")
    (outside_dir / "task.yaml").write_text("task_id: outside\ntags: [general]\n", encoding="utf-8")

    real_resolve = Path.resolve

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if self == dir_escape:
            return real_resolve(outside_dir, strict=strict)
        if self == yaml_escape / "task.yaml":
            return real_resolve(outside_dir / "task.yaml", strict=strict)
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)

    read_paths: list[str] = []
    real_load = run_task.load_task_yaml

    def tracking_load(path: str) -> dict:
        read_paths.append(path)
        return real_load(path)

    with patch.object(run_task, "load_task_yaml", side_effect=tracking_load):
        discovered = run_task.discover_tasks(str(tasks_dir), tag="general")

    assert discovered == [str(valid_dir)]
    assert read_paths == [str(valid_dir / "task.yaml")]


def test_discover_tasks_skips_symlink_escapes_without_reading_yaml(
    tmp_path: Path,
) -> None:
    tasks_dir = tmp_path / "tasks"
    valid_dir = _make_task(tasks_dir, "T001_valid")
    (valid_dir / "task.yaml").write_text("task_id: T001_valid\ntags: [general]\n", encoding="utf-8")
    outside_dir = _make_task(tmp_path, "outside_task")
    (outside_dir / "task.yaml").write_text("task_id: outside\ntags: [general]\n", encoding="utf-8")

    _symlink_or_skip(tasks_dir / "T002_dir_escape", outside_dir, target_is_directory=True)
    yaml_escape_dir = tasks_dir / "T003_yaml_escape"
    yaml_escape_dir.mkdir()
    _symlink_or_skip(yaml_escape_dir / "task.yaml", outside_dir / "task.yaml")

    read_paths: list[str] = []
    real_load = run_task.load_task_yaml

    def tracking_load(path: str) -> dict:
        read_paths.append(path)
        return real_load(path)

    with patch.object(run_task, "load_task_yaml", side_effect=tracking_load):
        discovered = run_task.discover_tasks(str(tasks_dir), tag="general")

    assert discovered == [str(valid_dir)]
    assert read_paths == [str(valid_dir / "task.yaml")]
