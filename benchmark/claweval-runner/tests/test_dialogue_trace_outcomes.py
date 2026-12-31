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


"""Dialogue outcomes must survive the handoff from worker to trace converter."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ce_runner import agent, batch_runner, infra, pipeline, run_task, sandbox
from ce_runner.session_trace_converter import convert_session_to_trace

from .test_batch_resume import _make_batch_args, _patch_batch_env
from .test_sandbox_lifecycle_and_snapshot_hardening import _install_fake_claw_eval


def _message(role, text):
    return (
        json.dumps({"type": "message", "message": {"role": role, "content": text}})
        + "\n"
    )


def _outcome(path):
    end = json.loads(Path(path).read_text(encoding="utf-8").splitlines()[-1])
    assert end["type"] == "trace_end"
    return (
        end["user_agent_rounds"],
        end["user_agent_max_rounds"],
        end["user_agent_done"],
    )


def test_batch_keeps_each_dialogue_outcome_until_delayed_conversion(
    tmp_path, monkeypatch
):
    tasks = tmp_path / "tasks"
    task = tasks / "C001"
    task.mkdir(parents=True)
    (task / "task.yaml").write_text(
        "task_id: C001\nprompt: Schedule\nuser_agent:\n  enabled: true\n  max_rounds: 2\n",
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
    monkeypatch.setattr(
        batch_runner, "convert_and_grade_sandbox", sandbox.convert_and_grade_sandbox
    )
    monkeypatch.setattr(infra, "cleanup_session", lambda *args: None)
    monkeypatch.setattr(agent._tls, "reason", "", raising=False)
    monkeypatch.setattr(pipeline, "phase_grade", lambda *args, **kwargs: {})
    # The worker completes all three trials before the grading pool sees any of them.
    # First satisfied immediately, second hit the limit, third satisfied after a reply.
    replies = Mock(side_effect=[None, "Monday", "In Paris", "Friday", None])
    monkeypatch.setattr(agent, "_call_user_agent_llm", replies)

    def first(session_id, *args, **kwargs):
        path = tmp_path / f"{session_id}.jsonl"
        path.write_text(_message("user", "Schedule") + _message("assistant", "When?"))
        return str(path)

    def followup(session_id, message, *args, **kwargs):
        path = tmp_path / f"{session_id}.jsonl"
        with path.open("a", encoding="utf-8") as file:
            file.write(_message("user", message) + _message("assistant", "Recorded"))
        return str(path)

    monkeypatch.setattr(agent, "run_agent", first)
    monkeypatch.setattr(agent, "_run_agent_continue", followup)
    batch_runner.run_batch(
        _make_batch_args(tasks, trials=3),
        get_judge_config=lambda _: {"model": "test", "base_url": "offline"},
        get_model_config=lambda _: {"model_id": "test", "base_url": "offline"},
        get_user_agent_config=lambda _: {"api_key": "offline"},
        discover_tasks=run_task.discover_tasks,
    )

    trials = json.loads((traces / "batch_results.json").read_text())[0]["trials"]
    assert replies.call_count == 5
    assert all(not trial["error"] for trial in trials)
    assert [_outcome(trial["trace_file"]) for trial in trials] == [
        (0, 2, True),
        (2, 2, False),
        (1, 2, True),
    ]


@pytest.mark.parametrize("archive_available", [True, False])
def test_single_trial_passes_explicit_completion_to_the_converter(
    tmp_path, monkeypatch, archive_available
):
    task = tmp_path / "task.yaml"
    task.write_text("task_id: C001\nuser_agent:\n  enabled: true\n")
    session = tmp_path / "request.jsonl"
    session.write_text(_message("user", "When?") + _message("assistant", "Monday"))
    traces = tmp_path / "traces"
    traces.mkdir()
    definition = SimpleNamespace(
        task_id="C001", sandbox_files=[], sandbox_grader_files=[], local_grader_files=[]
    )
    runner = Mock()
    runner.inject_files.return_value = runner.inject_grader_files.return_value = 0
    runner.start_container.return_value = SimpleNamespace(
        sandbox_url="http://localhost"
    )
    _install_fake_claw_eval(monkeypatch, definition, lambda _: runner)
    monkeypatch.setattr(agent._tls, "reason", "", raising=False)
    monkeypatch.setattr(agent, "run_agent", Mock(return_value=str(session)))
    monkeypatch.setattr(agent, "_call_user_agent_llm", Mock(return_value=None))
    monkeypatch.setattr(
        infra, "configure_tools", Mock(return_value=("fixture", None, None))
    )
    for name in (
        "start_mock_services",
        "reset_services",
        "cleanup_mock_services",
        "restart_gateway",
        "kill_mcp_bridges",
        "cleanup_session",
    ):
        monkeypatch.setattr(infra, name, Mock(return_value=True))
    monkeypatch.setattr(sandbox, "collect_env_snapshot", Mock(return_value={}))
    monkeypatch.setattr(pipeline, "phase_grade", Mock(return_value={}))
    monkeypatch.setattr(run_task, "require_valid_config", lambda *args: None)
    monkeypatch.setattr(
        run_task, "get_user_agent_config", lambda _: {"api_key": "offline"}
    )
    monkeypatch.setattr(run_task, "check_gateway", lambda _: 1)
    monkeypatch.setattr(run_task, "make_trace_dir", lambda _: str(traces))
    cleanup = Mock()
    monkeypatch.setattr(run_task, "cleanup_config", cleanup)
    if not archive_available:
        (traces / "sessions").write_text("occupied", encoding="utf-8")
    original = session.read_bytes()

    run_task.run_single(SimpleNamespace(task=str(task), timeout=5, trace_prefix="test"))

    (entry,) = json.loads((traces / "session_map.json").read_text())["entries"]
    assert _outcome(traces / entry["trace_file"]) == (0, 8, True)
    cleanup.assert_called_once()
    preserved = cleanup.call_args.kwargs["preserve_session_file"]
    if archive_available:
        assert (traces / entry["session_file"]).read_bytes() == original
        assert preserved is None
    else:
        assert entry["session_file"] == ""
        assert preserved == str(session)
        assert session.read_bytes() == original


@pytest.mark.parametrize("enabled", [True, False])
def test_archived_session_only_reports_observed_replies(tmp_path, enabled):
    session = tmp_path / "history.jsonl"
    session.write_text(
        _message("user", "Schedule")
        + _message("assistant", "When?")
        + _message("user", "[user_agent]\nMonday")
        + _message("assistant", "You said [user_agent] and [DONE]"),
        encoding="utf-8",
    )
    output = tmp_path / "trace.jsonl"
    convert_session_to_trace(
        str(session),
        {"task_id": "C001", "user_agent": {"enabled": enabled, "max_rounds": 4}},
        str(output),
        preloaded_audit_data={},
    )
    # A satisfied UserAgent emits no transcript message. Never infer it from text.
    assert _outcome(output) == ((1, 4, False) if enabled else (0, 0, False))


def test_cut_off_followup_stops_before_simulated_user(tmp_path, monkeypatch):
    task = tmp_path / "task.yaml"
    task.write_text("task_id: C001\nuser_agent:\n  max_rounds: 1\n", encoding="utf-8")
    session = tmp_path / "turns.jsonl"
    session.write_text(
        _message("assistant", "Which day?") + _message("user", "Friday").rstrip()[:-1],
        encoding="utf-8",
    )
    monkeypatch.setattr(agent, "run_agent", Mock(return_value=str(session)))
    user = Mock(return_value=None)
    error = Mock()
    monkeypatch.setattr(agent, "_call_user_agent_llm", user)
    monkeypatch.setattr(agent, "_set_agent_error", error)

    assert agent.run_agent_with_user_agent("C001", str(task), 10, {}) == ""
    user.assert_not_called()
    error.assert_called_once_with("dialogue_reply_missing")


@pytest.mark.parametrize("pending", [True, False])
def test_reordered_assistant_events_control_dialogue(tmp_path, monkeypatch, pending):
    task = tmp_path / "task.yaml"
    task.write_text("task_id: C001\nuser_agent:\n  max_rounds: 1\n")
    session = tmp_path / "turns.jsonl"
    tool = [{"type": "toolCall", "id": "call", "name": "lookup", "arguments": {}}]
    messages = [
        ("2026-12-21T12:00:00Z", "user", "Check"),
        ("2026-12-21T12:00:02Z", "assistant", tool if pending else "Final"),
        ("2026-12-21T12:00:01Z", "assistant", "Draft" if pending else tool),
    ]
    session.write_text("".join(
        json.dumps({"type": "message", "timestamp": ts,
                    "message": {"role": role, "content": content}}) + "\n"
        for ts, role, content in messages
    ))
    monkeypatch.setattr(agent, "run_agent", Mock(return_value=str(session)))
    user = Mock(return_value=None)
    monkeypatch.setattr(agent, "_call_user_agent_llm", user)
    monkeypatch.setattr(agent, "last_agent_error", lambda: "")
    progress = agent.DialogueProgress()
    agent.run_agent_with_user_agent("C001", str(task), 10, {}, progress=progress)
    if pending:
        user.assert_not_called()
        assert not progress.done
    else:
        user.assert_called_once_with({}, "", [
            {"role": "user", "text": "Check"},
            {"role": "assistant", "text": "Final"},
        ])
        assert progress.done
