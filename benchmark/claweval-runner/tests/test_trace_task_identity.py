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

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import run_task_compare
from tests.helpers import find_latest_trace


def test_compare_requires_exact_case_for_ambiguous_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(run_task_compare, "TASKS_DIR", tmp_path)
    first = tmp_path / "T001_lookup"
    second = tmp_path / "T001_LOOKUP"
    first.mkdir()
    if second.exists():
        pytest.skip("requires a case-sensitive filesystem")
    (first / "task.yaml").write_text("task_id: T001_lookup\n", encoding="utf-8")
    second.mkdir()
    query = "t001_Lookup"
    assert run_task_compare.find_task_dir(query) == first
    (second / "task.yaml").write_text("task_id: T001_LOOKUP\n", encoding="utf-8")
    assert run_task_compare.find_task_dir(first.name) == first
    assert run_task_compare.find_task_dir(second.name) == second

    runner = Mock(return_value=None)
    monkeypatch.setattr(run_task_compare, "run_native", runner)
    monkeypatch.setattr(sys, "argv", ["compare", "--mode", "native", query])
    with pytest.raises(SystemExit) as error:
        run_task_compare.main()
    runner.assert_not_called()
    assert error.value.code == 2
    message = capsys.readouterr().err
    assert "ambiguous" in message and query in message


@pytest.mark.parametrize("task_id", ["T001_lookup", "T001_[a]"])
def test_latest_trace_matches_full_task_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, task_id: str
) -> None:
    monkeypatch.setattr(run_task_compare, "CLAW_EVAL_DIR", tmp_path)
    traces = tmp_path / "traces"
    run = traces / "openclaw_batch"
    run.mkdir(parents=True)

    older = run / f"{task_id}_00000001.jsonl"
    latest = run / f"{task_id}_00000002.jsonl"
    other = run / f"{task_id}_extended_00000003.jsonl"
    for stamp, trace in enumerate((older, latest, other), start=1):
        trace.touch()
        os.utime(trace, (stamp, stamp))

    assert run_task_compare._find_latest_trace(task_id, None) == latest
    assert find_latest_trace(traces, task_id, "openclaw") == (latest, run.name)

    older.unlink()
    latest.unlink()
    assert run_task_compare._find_latest_trace(task_id, None) is None
    assert find_latest_trace(traces, task_id, "openclaw") == (None, "")


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("mode", ["native", "ce-runner"])
def test_successful_process_needs_nonempty_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, mode: str
) -> None:
    task = "T001_lookup"
    tasks = tmp_path / "tasks"
    (tasks / task).mkdir(parents=True)
    (tasks / task / "task.yaml").write_text(f"task_id: {task}\n", encoding="utf-8")
    monkeypatch.setattr(run_task_compare, "TASKS_DIR", tasks)
    monkeypatch.setattr(run_task_compare, "CLAW_EVAL_DIR", tmp_path)
    trace = tmp_path / "traces" / "run" / f"{task}_12345678.jsonl"
    trace.parent.mkdir(parents=True)
    if batch:
        trace.write_bytes(b"archived\n")

    def run(cmd: list[str], cwd: str) -> subprocess.CompletedProcess:
        trace.write_bytes(b"")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    args = ["--batch", "--tasks", task] if batch else [task]
    monkeypatch.setattr(sys, "argv", ["compare", "--mode", mode, *args])
    with pytest.raises(SystemExit) as error:
        run_task_compare.main()
    assert error.value.code == 1


def test_empty_placeholder_does_not_hide_new_trace(tmp_path, monkeypatch):
    monkeypatch.setattr(run_task_compare, "CLAW_EVAL_DIR", tmp_path)
    run = tmp_path / "traces" / "run"
    run.mkdir(parents=True)
    fresh = run / "T001_00000001.jsonl"
    fresh.write_bytes(b"{}\n")
    os.utime(fresh, (1, 1))
    (run / "T001_00000002.jsonl").touch()
    assert run_task_compare._changed_traces(["T001"], {}) == {"T001": fresh}


@pytest.mark.parametrize("batch", [False, True])
def test_second_backend_cannot_reuse_first_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    task = "T001_lookup"
    tasks = tmp_path / "tasks"
    (tasks / task).mkdir(parents=True)
    (tasks / task / "task.yaml").touch()
    monkeypatch.setattr(run_task_compare, "TASKS_DIR", tasks)
    monkeypatch.setattr(run_task_compare, "CLAW_EVAL_DIR", tmp_path)
    trace = tmp_path / "traces" / "run" / f"{task}_12345678.jsonl"

    def run(cmd: list[str], cwd: str) -> subprocess.CompletedProcess:
        if cmd[0] == "claw-eval":
            trace.parent.mkdir(parents=True)
            trace.write_bytes(b"native")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    args = ["--batch", "--tasks", task] if batch else [task]
    monkeypatch.setattr(sys, "argv", ["compare", *args])
    with pytest.raises(SystemExit) as error:
        run_task_compare.main()
    assert error.value.code == 1
    assert trace.read_bytes() == b"native"


@pytest.mark.parametrize("mode", ["native", "ce_runner"])
def test_batch_ignores_unchanged_files_and_accepts_rewrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(run_task_compare, "CLAW_EVAL_DIR", tmp_path)
    run = tmp_path / "traces" / "archive"
    run.mkdir(parents=True)
    stale = run / "T001_[a]_00000001.jsonl"
    updated = run / "T001_[a]_00000002.jsonl"
    absent = run / "T002_test_00000003.jsonl"
    for path in (stale, updated, absent):
        path.write_bytes(b"old")
        os.utime(path, (42, 42))

    def rewrite(cmd: list[str], cwd: str) -> subprocess.CompletedProcess:
        updated.write_bytes(b"new trace")
        os.utime(updated, (1, 1))
        (run / "T002_test_extra_00000004.jsonl").touch()
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", rewrite)
    runner = getattr(run_task_compare, f"run_{mode}_batch")
    assert runner(["T001_[a]", "T002_test"]) == {
        "T001_[a]": updated,
        "T002_test": None,
    }


@pytest.mark.parametrize("mode", ["native", "ce-runner"])
def test_single_mode_requires_a_fresh_trace_from_only_that_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(run_task_compare, "CLAW_EVAL_DIR", tmp_path)
    monkeypatch.setattr(run_task_compare, "find_task_dir", lambda _: tmp_path / "T001")
    monkeypatch.setattr(sys, "argv", ["compare", "T001", "--mode", mode])
    trace = tmp_path / "traces" / "run" / "T001_12345678.jsonl"

    def write(cmd: list[str], cwd: str) -> subprocess.CompletedProcess:
        trace.parent.mkdir(parents=True)
        trace.write_bytes(b"fresh")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", write)
    run_task_compare.main()
    monkeypatch.setattr(
        subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0))
    )
    with pytest.raises(SystemExit) as error:
        run_task_compare.main()
    assert error.value.code == 1


@pytest.mark.parametrize("mode", ["native", "ce-runner"])
def test_batch_accepts_replacement_with_same_mtime_and_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(run_task_compare, "CLAW_EVAL_DIR", tmp_path)
    trace = tmp_path / "traces" / "run" / "T001_00000001.jsonl"
    trace.parent.mkdir(parents=True)
    trace.write_bytes(b"old")
    os.utime(trace, (42, 42))
    before = trace.stat()

    def replace(cmd: list[str], cwd: str) -> subprocess.CompletedProcess:
        replacement = trace.with_suffix(".tmp")
        replacement.write_bytes(b"new")
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(replacement, trace)
        after = trace.stat()
        assert after.st_ino != before.st_ino
        assert after.st_mtime_ns == before.st_mtime_ns
        assert after.st_size == before.st_size
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", replace)
    monkeypatch.setattr(
        sys, "argv", ["compare", "--batch", "--tasks", "T001", "--mode", mode]
    )
    run_task_compare.main()
    assert trace.read_bytes() == b"new"


@pytest.mark.parametrize(
    ("mode", "failed", "expected"),
    [
        ("native", "claw-eval", ["claw-eval"]),
        ("ce-runner", "ce-runner", ["ce-runner"]),
        ("both", "claw-eval", ["claw-eval", "ce-runner"]),
        ("both", "ce-runner", ["claw-eval", "ce-runner"]),
        ("both", None, ["claw-eval", "ce-runner"]),
    ],
)
def test_filtered_batch_checks_each_process_without_explicit_ids(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    failed: str | None,
    expected: list[str],
) -> None:
    calls = []

    def run(cmd: list[str], cwd: str) -> subprocess.CompletedProcess:
        calls.append(cmd[0])
        assert cmd[cmd.index("--tag") + 1] == "general"
        return subprocess.CompletedProcess(cmd, 7 if cmd[0] == failed else 0)

    monkeypatch.setattr(subprocess, "run", run)
    argv = ["compare", "--batch", "--tag", "general", "--mode", mode]
    monkeypatch.setattr(sys, "argv", argv)
    if failed:
        with pytest.raises(SystemExit) as error:
            run_task_compare.main()
        assert error.value.code == 1
    else:
        run_task_compare.main()
    assert calls == expected
    output = capsys.readouterr().out
    assert "0/0 succeeded" not in output
    if failed:
        assert "exit code 7" in output


@pytest.mark.parametrize(
    ("local_range", "native_range"),
    [(None, "3-5"), ("2-2", "4-4"), ("2-10", "4-5")],
)
def test_native_prefix_uses_positions_in_full_task_inventory(
    tmp_path, monkeypatch, local_range, native_range
):
    tasks = tmp_path / "tasks"
    for name in ("T03", "T01", "AT", "T02", "M", "t04", "T00"):
        folder = tasks / name
        folder.mkdir(parents=True)
        if name != "T00":
            (folder / "task.yaml").touch()
    monkeypatch.setattr(run_task_compare, "TASKS_DIR", tasks)
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    argv = ["compare", "--batch", "--prefix", "T"]
    if local_range:
        argv.extend(["--range", local_range])
    monkeypatch.setattr(sys, "argv", argv)
    run_task_compare.main()
    native, ce = [call.args[0] for call in run.call_args_list]
    assert "--prefix" not in native and "--filter" not in native
    assert native[native.index("--range") + 1] == native_range
    assert ce[ce.index("--prefix") + 1] == "T"
    if local_range:
        assert ce[ce.index("--range") + 1] == local_range


@pytest.mark.parametrize("selection", ["2-3", "0-1", "1-4:2", "3-1"])
def test_invalid_native_prefix_slice_launches_neither_backend(tmp_path, monkeypatch, selection):
    task = tmp_path / "T001"
    task.mkdir()
    (task / "task.yaml").touch()
    monkeypatch.setattr(run_task_compare, "TASKS_DIR", tmp_path)
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["compare", "--batch", "--prefix", "T", "--range", selection])
    with pytest.raises(SystemExit) as error:
        run_task_compare.main()
    assert error.value.code == 1
    run.assert_not_called()


@pytest.mark.parametrize("option", ["--tag", "--filter", "--tasks-file", "--tasks"])
def test_native_prefix_rejects_conflicting_selectors(monkeypatch, option):
    run = Mock(return_value=subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["compare", "--batch", "--prefix", "T", option, "T1"])
    with pytest.raises(SystemExit) as error:
        run_task_compare.main()
    assert error.value.code == 1
    run.assert_not_called()


@pytest.mark.parametrize("backend", ["native", "ce_runner"])
def test_failed_batch_keeps_explicit_task_map(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    monkeypatch.setattr(
        subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 7))
    )
    run = getattr(run_task_compare, f"run_{backend}_batch")
    assert run(["T001", "T002"]) == {"T001": None, "T002": None}


def test_explicit_batch_requires_all_requested_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        run_task_compare,
        "run_native_batch",
        lambda **kw: {"T001": tmp_path / "a.jsonl"},
    )
    argv = ["compare", "--batch", "--mode", "native", "--tasks", "T001", "T002"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as error:
        run_task_compare.main()
    assert error.value.code == 1


@pytest.mark.parametrize("mode", ["native", "ce-runner"])
def test_compare_matches_declared_task_id_when_directory_is_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(run_task_compare, "CLAW_EVAL_DIR", tmp_path)
    task_dir = tmp_path / "tasks" / "T002_work"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text("task_id: T002_lookup\n", encoding="utf-8")
    run_dir = tmp_path / "traces" / "run"
    run_dir.mkdir(parents=True)
    stale = run_dir / "T002_lookup_00000001.jsonl"
    stale.write_text("{}\n", encoding="utf-8")
    fresh = run_dir / "T002_lookup_00000002.jsonl"

    def run(cmd: list[str], cwd: str) -> subprocess.CompletedProcess:
        assert str(task_dir) in cmd
        (run_dir / "T002_work_00000002.jsonl").write_text("{}\n", encoding="utf-8")
        fresh.write_text("{}\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    runner = run_task_compare.run_native if mode == "native" else run_task_compare.run_ce_runner
    assert runner(task_dir) == fresh


@pytest.mark.parametrize("mode", ["native", "ce-runner"])
def test_compare_rejects_trace_named_after_renamed_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(run_task_compare, "CLAW_EVAL_DIR", tmp_path)
    task_dir = tmp_path / "tasks" / "T002_work"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text("task_id: T002_lookup\n", encoding="utf-8")
    run_dir = tmp_path / "traces" / "run"
    run_dir.mkdir(parents=True)

    def run(cmd: list[str], cwd: str) -> subprocess.CompletedProcess:
        (run_dir / "T002_work_00000002.jsonl").write_text("{}\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    runner = run_task_compare.run_native if mode == "native" else run_task_compare.run_ce_runner
    assert runner(task_dir) is None


def test_compare_falls_back_to_directory_name_without_declared_task_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_task_compare, "CLAW_EVAL_DIR", tmp_path)
    task_dir = tmp_path / "tasks" / "T003_plain"
    task_dir.mkdir(parents=True)
    (task_dir / "task.yaml").write_text("task_name: Plain\n", encoding="utf-8")
    run_dir = tmp_path / "traces" / "run"
    run_dir.mkdir(parents=True)
    fresh = run_dir / "T003_plain_00000002.jsonl"

    def run(cmd: list[str], cwd: str) -> subprocess.CompletedProcess:
        fresh.write_text("{}\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    assert run_task_compare.run_ce_runner(task_dir) == fresh
