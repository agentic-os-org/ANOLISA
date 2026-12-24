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

"""A score belongs to the prompt files that were present at execution."""

import json
from pathlib import Path

import pytest

from ce_runner import batch_runner, run_task
from tests.test_batch_resume import _make_batch_args, _make_task_dir, _patch_batch_env


@pytest.fixture
def batch(tmp_path, monkeypatch):
    tasks, traces = tmp_path / "tasks", tmp_path / "traces"
    directory = _make_task_dir(tasks, "T001", "T001")
    traces.mkdir()
    task = directory / "task.yaml"
    with task.open("a", encoding="utf-8") as stream:
        stream.write(
            "prompt:\n  text: Read both\n  attachments: [report.txt, chart.png]\n"
        )
    (directory / "report.txt").write_bytes(b"pass")
    (directory / "chart.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff")
    work, gateway, outcomes = [], [], {}
    _patch_batch_env(
        monkeypatch,
        executed_calls=work,
        setup_chunks=[],
        gateway_calls=gateway,
        score_by_call=outcomes,
    )
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(traces))
    monkeypatch.setattr(
        "ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "sessions")
    )

    def run(*, resume=False, retry=False, trials=1):
        args = _make_batch_args(
            tasks,
            trials=trials,
            resume_from=str(traces) if resume else None,
            retry_failed=retry,
        )
        batch_runner.run_batch(
            args,
            get_judge_config=lambda _: {
                "model": "judge",
                "api_key": "k",
                "base_url": "offline",
            },
            get_model_config=lambda _: {
                "model_id": "agent",
                "api_key": "k",
                "base_url": "offline",
            },
            get_user_agent_config=lambda _: {},
            discover_tasks=run_task.discover_tasks,
        )

    return directory, traces, work, gateway, outcomes, run


def snapshot(traces: Path):
    return {p.name: p.read_bytes() for p in traces.glob("*.json")}


@pytest.mark.parametrize("change", ["same-size", "binary", "removed", "restored"])
def test_resume_does_not_reuse_a_score_for_different_prompt_files(batch, change):
    task, traces, work, gateway, _, run = batch
    report, image = task / "report.txt", task / "chart.png"
    if change == "restored":
        report.unlink()
    run()
    before = snapshot(traces)
    assert json.loads(before["batch_results.json"])[0]["avg_passed"] is True
    if change == "binary":
        image.write_bytes(image.read_bytes()[:-1] + b"\x01")
    elif change == "removed":
        image.unlink()
    else:
        report.write_bytes(b"fail")
    gateway.clear()
    with pytest.raises(SystemExit) as exc:
        run(resume=True)
    assert exc.value.code == 1
    assert not gateway
    assert work == [("T001", 1)]
    assert snapshot(traces) == before


def test_retry_cannot_mix_a_retained_failure_and_new_input(batch):
    task, traces, work, gateway, errors, run = batch
    errors["T001", 1] = {"passed": False, "task_score": 0.0}
    errors["T001", 2] = {"passed": False, "task_score": 0.0, "error": "agent offline"}
    run(trials=2)
    before = snapshot(traces)
    errors.clear()
    (task / "report.txt").write_bytes(b"edited")
    gateway.clear()
    with pytest.raises(SystemExit):
        run(resume=True, retry=True, trials=2)
    assert snapshot(traces) == before
    assert not gateway
    assert work == [("T001", 1), ("T001", 2)]
    (task / "report.txt").write_bytes(b"pass")
    run(resume=True, retry=True, trials=2)
    assert work == [("T001", 1), ("T001", 2), ("T001", 2)]


def test_retry_can_establish_new_inputs_after_all_errors_are_discarded(batch):
    task, traces, work, _, errors, run = batch
    errors["T001", 1] = {"passed": False, "task_score": 0.0, "error": "offline"}
    run()
    errors.clear()
    report = task / "report.txt"
    report.write_bytes(b"new!")
    run(resume=True, retry=True)
    assert json.loads((traces / "batch_results.json").read_text())[0]["avg_passed"]
    run(resume=True)
    assert work == [("T001", 1), ("T001", 1)]
    report.write_bytes(b"pass")
    with pytest.raises(SystemExit):
        run(resume=True)


def test_identical_files_after_relocation_and_legacy_checkpoint(batch):
    task, traces, work, _, _, run = batch
    run()
    checkpoint = traces / "batch_checkpoint.json"
    data = json.loads(checkpoint.read_text())
    task.rename(task.with_name("T001_moved"))
    run(resume=True)
    data.pop("task_attachment_sha256", None)
    checkpoint.write_text(json.dumps(data), encoding="utf-8")
    run(resume=True)
    assert work == [("T001", 1)]
    saved = json.loads(checkpoint.read_text())["task_attachment_sha256"]["T001"]
    assert len(saved) == 2
    assert all(len(bytes.fromhex(digest)) == 32 for digest in saved)


def test_unverifiable_file_does_not_replace_the_previous_checkpoint(batch):
    task, traces, _, gateway, _, run = batch
    run()
    before = snapshot(traces)
    report = task / "report.txt"
    report.unlink()
    report.mkdir()
    gateway.clear()
    with pytest.raises(SystemExit):
        run(resume=True)
    assert not gateway
    assert snapshot(traces) == before


def test_change_while_waiting_for_worker_cannot_be_graded(batch, monkeypatch):
    task, traces, work, _, _, run = batch
    setup = batch_runner.setup_parallel_workers

    def swap(*args, **kwargs):
        slots = setup(*args, **kwargs)
        (task / "report.txt").write_bytes(b"fail")
        return slots

    monkeypatch.setattr(batch_runner, "setup_parallel_workers", swap)
    with pytest.raises(SystemExit):
        run()
    assert not work
    if (traces / "batch_results.json").exists():
        assert not json.loads((traces / "batch_results.json").read_text())
