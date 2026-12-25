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

"""A follow-up must not hide a failed assistant turn from ClawEval."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from ce_runner import (
    agent,
    batch_resume,
    batch_runner,
    infra,
    pipeline,
    run_task,
    sandbox,
)
from tests.test_batch_resume import _make_batch_args, _patch_batch_env


def message(role: str, text: str | list, second: int, reason: str | None = None) -> str:
    msg = {"role": role, "content": text}
    if reason:
        msg["stopReason"] = reason
    event = {
        "type": "message",
        "timestamp": f"2026-07-03T12:00:{second:02d}Z",
        "message": msg,
    }
    return json.dumps(event) + "\n"


@pytest.mark.parametrize(
    ("stage", "reason", "limit"),
    [
        ("initial", "error", 2),
        ("followup", "aborted", 2),
        ("followup", "error", 1),
        ("recovered", "error", 2),
        ("initial", "length", 2),
        ("followup", "length", 1),
        ("recovered", "length", 2),
        ("initial", "toolUse", 2),
        ("followup", "toolUse", 2),
        ("followup", "toolUse", 1),
        ("recovered", "toolUse", 2),
    ],
)
def test_failed_turn_stays_retryable_in_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, reason: str, limit: int
) -> None:
    tasks = tmp_path / "tasks"
    task = tasks / "C001"
    task.mkdir(parents=True)
    (task / "task.yaml").write_text(
        "task_id: C001\nprompt: Book a meeting\nuser_agent:\n"
        f"  enabled: true\n  max_rounds: {limit}\n",
        encoding="utf-8",
    )
    traces = tmp_path / "traces"
    traces.mkdir()
    _patch_batch_env(
        monkeypatch,
        executed_calls=[],
        setup_chunks=[],
        gateway_calls=[],
        score_by_call={},
    )
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(traces))
    monkeypatch.setattr(
        "ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "sessions")
    )
    monkeypatch.setattr(infra, "cleanup_session", lambda *args: None)
    monkeypatch.setattr(
        batch_runner, "convert_and_grade_sandbox", sandbox.convert_and_grade_sandbox
    )
    grade = Mock(return_value={"passed": True, "task_score": 1.0})
    monkeypatch.setattr(pipeline, "phase_grade", grade)
    simulated_user = Mock(side_effect=["Friday", "Yes", None])
    monkeypatch.setattr(agent, "_call_user_agent_llm", simulated_user)
    path = tmp_path / "current.jsonl"

    def first(*args: Any, **kwargs: Any) -> str:
        rows = message("user", "Book a meeting", 0)
        if stage != "initial":
            rows += message("assistant", "Which day?", 2, "stop")
        if stage != "followup":
            # In the recovery case the failed attempt is physically last,
            # but its timestamp precedes the successful answer.
            rows += message("assistant", "Looking up the calendar", 1, reason)
        path.write_text(rows, encoding="utf-8")
        return str(path)

    def followup(sid: str, prompt: str, *args: Any, **kwargs: Any) -> str:
        index = simulated_user.call_count
        failed = stage == "followup" and index == 1
        with path.open("a", encoding="utf-8") as f:
            f.write(message("user", prompt, 2 * index + 1))
            f.write(
                message(
                    "assistant",
                    [] if failed else "Recorded",
                    2 * index + 2,
                    reason if failed else "stop",
                )
            )
        return str(path)

    monkeypatch.setattr(agent, "run_agent", first)
    monkeypatch.setattr(agent, "_run_agent_continue", followup)
    batch_runner.run_batch(
        _make_batch_args(tasks),
        get_judge_config=lambda _: {"model": "test", "base_url": "offline"},
        get_model_config=lambda _: {"model_id": "test", "base_url": "offline"},
        get_user_agent_config=lambda _: {"api_key": "offline"},
        discover_tasks=run_task.discover_tasks,
    )
    trial = json.loads((traces / "batch_results.json").read_text(encoding="utf-8"))[0][
        "trials"
    ][0]
    retained, pending = batch_resume.load_resume_state(
        traces, ["C001"], trials=1, retry_failed=True
    )
    if stage == "recovered":
        assert not trial["error"]
        assert len(retained) == 1
        assert not pending.get("C001")
        grade.assert_called_once()
    else:
        assert not retained
        assert pending["C001"] == [1]
        assert trial["error"] == f"agent failed: dialogue_turn_{reason}"
        assert simulated_user.call_count == (0 if stage == "initial" else 1)
        grade.assert_not_called()
