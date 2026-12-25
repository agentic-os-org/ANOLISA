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

"""Batch resume must not combine trials declared for different agent models."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ce_runner import batch_runner, run_task
from tests.test_batch_resume import _make_batch_args, _make_task_dir, _patch_batch_env

Batch = tuple[Path, Path, list, list, dict, Callable[..., dict]]


@pytest.fixture
def batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Batch:
    tasks, out = tmp_path / "tasks", tmp_path / "output"
    _make_task_dir(tasks, "T001", "T001")
    out.mkdir()
    calls, gateway, scores = [], [], {}
    _patch_batch_env(
        monkeypatch,
        executed_calls=calls,
        setup_chunks=[],
        gateway_calls=gateway,
        score_by_call=scores,
    )
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(out))
    monkeypatch.setattr(
        "ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "sessions")
    )

    def run(
        model: str,
        *,
        resume: bool = False,
        retry: bool = False,
        key: str = "fixture-key",
        env: bool = False,
    ) -> dict:
        config = {"model": {"api_key": key, "base_url": "offline", "model_id": model}}
        if env:
            monkeypatch.setenv("MODEL_ID", model)
            config["model"].pop("model_id")
        batch_runner.run_batch(
            _make_batch_args(
                tasks,
                trials=2,
                resume_from=str(out) if resume else None,
                retry_failed=retry,
            ),
            get_judge_config=lambda _: {
                "model": "same-judge",
                "api_key": "judge-key",
                "base_url": "offline",
            },
            get_model_config=lambda _: run_task.get_model_config(config),
            get_user_agent_config=lambda _: {},
            discover_tasks=run_task.discover_tasks,
        )
        return json.loads((out / "batch_checkpoint.json").read_bytes())

    return tasks, out, calls, gateway, scores, run


def _entries(checkpoint: dict) -> dict[int, dict]:
    return {
        row["trial"]["trial"]: row
        for row in checkpoint["entries"]
        if row["task_id"] == "T001"
    }


@pytest.mark.parametrize("passed", [True, False])
@pytest.mark.parametrize("retry", [True, False])
def test_retained_grade_blocks_another_agent_before_launch(
    batch: Batch, passed: bool, retry: bool
) -> None:
    tasks, out, calls, gateway, scores, run = batch
    scores["T001", 1] = {"passed": passed, "task_score": 1 if passed else 0.25}
    scores["T001", 2] = {"error": "worker timeout", "task_score": 0, "passed": False}
    run("model-a")
    if not retry:
        _make_task_dir(tasks, "T002", "T002")
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    calls.clear()
    gateway.clear()
    scores.clear()
    with pytest.raises(SystemExit) as exc:
        run("model-b", resume=True, retry=retry, env=True)
    assert exc.value.code == 1
    assert not calls and not gateway
    assert before == {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    restored = run("model-a", resume=True, retry=retry)
    assert _entries(restored)[1]["trial"]["passed"] is passed
    assert calls == ([("T001", 2)] if retry else [("T002", 1), ("T002", 2)])


def test_model_switch_after_only_errors_and_key_rotation(batch: Batch) -> None:
    _, out, calls, _, scores, run = batch
    for trial in (1, 2):
        scores["T001", trial] = {"error": "timeout", "passed": False, "task_score": 0}
    initial = run("model-a")
    assert all("agent_model" not in e for e in initial["entries"])
    scores.clear()
    calls.clear()
    completed = run(" model-b ", resume=True, retry=True, env=True)
    assert calls == [("T001", 1), ("T001", 2)]
    assert [row["agent_model"] for row in completed["entries"]] == ["model-b"] * 2
    calls.clear()
    again = run("model-b", resume=True, key="replacement-key")
    assert not calls
    assert again["entries"] == completed["entries"]
    for p in out.glob("*.json"):
        assert "replacement-key" not in p.read_text(encoding="utf-8")


@pytest.mark.parametrize("legacy", [False, True])
def test_unmarked_grades_do_not_acquire_the_retry_model(
    batch: Batch, legacy: bool
) -> None:
    _, out, calls, _, scores, run = batch
    scores["T001", 2] = {"error": "worker timeout", "passed": False, "task_score": 0}
    original = run("old")
    path = out / "batch_checkpoint.json"
    if legacy:
        path.unlink()
    else:
        for row in original["entries"]:
            row.pop("agent_model", None)
        path.write_text(json.dumps(original), encoding="utf-8")
    calls.clear()
    scores.clear()
    saved = _entries(run("new", resume=True, retry=True))
    assert calls == [("T001", 2)]
    assert "agent_model" not in saved[1]
    assert saved[2]["agent_model"] == "new"
    assert _entries(run("new", resume=True)) == saved
    with pytest.raises(SystemExit):
        run("third", resume=True)
    assert calls == [("T001", 2)]


@pytest.mark.parametrize("bad", [None, False, "  ", ["model-a"]])
def test_invalid_model_evidence_does_not_get_rewritten(batch: Batch, bad: Any) -> None:
    _, out, calls, gateway, _, run = batch
    state = run("model-a")
    state["entries"][0]["agent_model"] = bad
    path = out / "batch_checkpoint.json"
    raw = json.dumps(state).encode()
    path.write_bytes(raw)
    calls.clear()
    gateway.clear()
    with pytest.raises(SystemExit):
        run("model-a", resume=True)
    assert not gateway and not calls
    assert path.read_bytes() == raw
