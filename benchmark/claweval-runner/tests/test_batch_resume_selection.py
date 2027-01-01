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

"""Resume keeps the campaign selection, including tasks with no trial yet."""

import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from ce_runner import batch_resume, batch_runner, run_task


@pytest.fixture(params=["checkpoint", "legacy"])
def interrupted_run(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    trace = tmp_path / "run"
    completed = {"trial": 1, "passed": True, "task_score": 1.0}
    if request.param == "legacy":
        trace.mkdir()
        results = [
            {"task_id": "T001", "trials": [completed]},
            {"task_id": "T002", "trials": [], "error": "worker unavailable"},
        ]
        (trace / "batch_results.json").write_text(json.dumps(results), encoding="utf-8")
        return trace

    # Chunk one finished, but the runner stopped before starting T002.
    batch_resume.write_batch_checkpoint(
        trace,
        [{"task_id": "T001", "trial": completed}],
        task_meta={"T001": {}, "T002": {}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=2,
    )
    return trace


@pytest.mark.parametrize("selection", ["T001", "T001,T003"])
@pytest.mark.parametrize("retry_failed", [False, True])
def test_resume_rejects_omitted_pending_task_before_setup(
    tmp_path: Path,
    interrupted_run: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    selection: str,
    retry_failed: bool,
) -> None:
    trace = interrupted_run
    for name in ("T001", "T002", "T003"):
        task = tmp_path / name
        task.mkdir()
        (task / "task.yaml").write_text(f"task_id: {name}\n", encoding="utf-8")

    before = {p.name: p.read_bytes() for p in trace.iterdir()}
    argv = [
        "ce-runner",
        "batch",
        "--tasks-dir",
        str(tmp_path),
        "--tasks-string",
        selection,
        "--resume-from",
        str(trace),
    ]
    if retry_failed:
        argv.append("--retry-failed")
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(batch_runner, "require_valid_config", lambda *_: None)
    setup = Mock(side_effect=AssertionError("started a truncated campaign"))
    monkeypatch.setattr(batch_runner, "check_gateway", setup)
    monkeypatch.setattr(batch_runner, "attach_log_file", setup)

    with pytest.raises(SystemExit) as exc:
        run_task.main()

    assert exc.value.code == 1
    assert "T002" in capsys.readouterr().out
    setup.assert_not_called()
    assert {p.name: p.read_bytes() for p in trace.iterdir()} == before


@pytest.mark.parametrize("retry_failed", [False, True])
def test_expanded_selection_cannot_inherit_an_unselected_pass(
    tmp_path: Path, retry_failed: bool
) -> None:
    checkpoint = {
        "schema_version": 1,
        "trials_per_task": 1,
        "selected_tasks": ["T001"],
        "entries": [{"task_id": "T002", "trial": {"trial": 1, "passed": True, "task_score": 1}}],
    }
    path = tmp_path / batch_resume.CHECKPOINT_FILENAME
    path.write_text(json.dumps(checkpoint), encoding="utf-8")
    with pytest.raises(ValueError, match="T002.*selected_tasks"):
        batch_resume.load_resume_state(tmp_path, ["T001", "T002"], 1, retry_failed=retry_failed)

    # Older writers did not always have a selection to record.
    del checkpoint["selected_tasks"]
    path.write_text(json.dumps(checkpoint), encoding="utf-8")
    _, pending = batch_resume.load_resume_state(tmp_path, ["T001", "T002"], 1)
    assert pending == {"T001": [1], "T002": []}


def test_mismatched_entry_does_not_replace_checkpoint(tmp_path: Path) -> None:
    path = tmp_path / batch_resume.CHECKPOINT_FILENAME
    path.write_bytes(b"previous")
    with pytest.raises(ValueError, match="T002.*selected_tasks"):
        batch_resume.write_batch_checkpoint(
            tmp_path,
            [{"task_id": "T002", "trial": {"trial": 1, "passed": True, "task_score": 1}}],
            task_meta={"T001": {}},
            trials_per_task=1,
            chunk_size=1,
            n_chunks=1,
        )
    assert path.read_bytes() == b"previous"


def test_reordered_superset_keeps_completed_trials(interrupted_run: Path) -> None:
    retained, pending = batch_resume.load_resume_state(
        interrupted_run, ["T002", "T001", "T003"], 1
    )
    assert [entry["task_id"] for entry in retained] == ["T001"]
    assert pending == {"T002": [1], "T001": [], "T003": [1]}


@pytest.mark.parametrize("invalid", [None, "T001", ["T001", " "], [["T001"]]])
def test_resume_rejects_invalid_saved_selection(
    tmp_path: Path, invalid: object
) -> None:
    checkpoint = {
        "schema_version": 1,
        "trials_per_task": 1,
        "selected_tasks": invalid,
        "entries": [],
    }
    (tmp_path / batch_resume.CHECKPOINT_FILENAME).write_text(
        json.dumps(checkpoint), encoding="utf-8"
    )

    with pytest.raises(ValueError, match="selected_tasks"):
        batch_resume.load_resume_state(tmp_path, ["T001"], 1)


@pytest.mark.parametrize("invalid", [None, " ", ["T002"]])
def test_legacy_task_without_trials_still_needs_an_id(
    tmp_path: Path, invalid: object
) -> None:
    results = [{"task_id": invalid, "trials": [], "error": "worker unavailable"}]
    (tmp_path / "batch_results.json").write_text(json.dumps(results), encoding="utf-8")

    with pytest.raises(ValueError, match="task_id"):
        batch_resume.load_resume_state(tmp_path, ["T001"], 1)


@pytest.mark.parametrize("selection", ["T001", "T001,T003"])
def test_legacy_damaged_summary_still_rejects_omitted_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    selection: str,
) -> None:
    trace = tmp_path / "run"
    trace.mkdir()
    completed = {"trial": 1, "passed": True, "task_score": 1.0}
    results = [
        {"task_id": "T001", "trials": [completed]},
        {"task_id": "T002", "trials": [completed]},
    ]
    (trace / "batch_results.json").write_text(json.dumps(results), encoding="utf-8")
    (trace / "batch_summary.json").write_text('{"trials_per_task":', encoding="utf-8")
    for name in ("T001", "T002", "T003"):
        task = tmp_path / name
        task.mkdir()
        (task / "task.yaml").write_text(f"task_id: {name}\n", encoding="utf-8")

    before = {p.name: p.read_bytes() for p in trace.iterdir()}
    argv = [
        "ce-runner",
        "batch",
        "--tasks-dir",
        str(tmp_path),
        "--tasks-string",
        selection,
        "--resume-from",
        str(trace),
    ]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(batch_runner, "require_valid_config", lambda *_: None)
    setup = Mock(side_effect=AssertionError("started a truncated campaign"))
    monkeypatch.setattr(batch_runner, "check_gateway", setup)
    monkeypatch.setattr(batch_runner, "attach_log_file", setup)

    with pytest.raises(SystemExit) as exc:
        run_task.main()

    assert exc.value.code == 1
    assert "T002" in capsys.readouterr().out
    setup.assert_not_called()
    assert {p.name: p.read_bytes() for p in trace.iterdir()} == before
