# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

"""A transcript written before a CLI failure is evidence, not a completed trial."""

import json
from pathlib import Path
from subprocess import TimeoutExpired
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ce_runner import agent


@pytest.mark.parametrize(
    ("failed_turn", "timed_out"),
    [
        ("initial", False),
        ("initial", True),
        ("followup", False),
        ("followup", True),
        (None, False),
    ],
)
def test_dialogue_returns_only_completed_cli_trials(
    tmp_path, monkeypatch, failed_turn, timed_out
):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(sessions))
    task = tmp_path / "task.yaml"
    task.write_text(
        "task_id: C01\nprompt: Ask for the delivery date\n"
        "user_agent:\n  enabled: true\n  max_rounds: 3\n",
        encoding="utf-8",
    )
    sid = "date-trial"
    transcript = sessions / f"{sid}.jsonl"
    replies = Mock(side_effect=["Friday", None])
    monkeypatch.setattr(agent, "_call_user_agent_llm", replies)
    monkeypatch.setattr(agent, "_terminate_process_group", lambda proc: None)

    def missing_process(pid):
        raise ProcessLookupError(pid)

    monkeypatch.setattr(agent.os, "getpgid", missing_process)

    def local_open(path, *args, **kwargs):
        if Path(path).parent == Path("/tmp"):
            path = tmp_path / Path(path).name
        return open(path, *args, **kwargs)

    monkeypatch.setattr(agent, "open", local_open, raising=False)

    def cli(cmd, *, stdout, stderr, **kwargs):
        message = cmd[cmd.index("--message") + 1]
        turn = "followup" if message.startswith("[user_agent]") else "initial"
        failed = turn == failed_turn
        # An initial run can write messages before exiting. A follow-up always
        # starts with a transcript already in place, even if it writes nothing.
        if turn == "initial" or not failed:
            with transcript.open("a", encoding="utf-8") as stream:
                for role, text in [("user", message), ("assistant", "Recorded")]:
                    event = {"role": role, "content": [{"type": "text", "text": text}]}
                    stream.write(
                        json.dumps({"type": "message", "message": event}) + "\n"
                    )
        if failed:
            stderr.write("gateway unavailable\n")
        else:
            json.dump({"result": {"meta": {"agentMeta": {"sessionId": sid}}}}, stdout)

        def communicate(timeout):
            if failed and timed_out:
                raise TimeoutExpired(cmd, timeout)

        return SimpleNamespace(
            pid=4242,
            returncode=17 if failed and not timed_out else 0,
            communicate=communicate,
            wait=lambda **kw: 0,
        )

    monkeypatch.setattr(agent.subprocess, "Popen", cli)
    result = agent.run_agent_with_user_agent(sid, str(task), 10, {})
    assert transcript.is_file()
    if failed_turn is None:
        assert Path(result) == transcript
        assert replies.call_count == 2
        assert agent.last_agent_error() == ""
    else:
        assert result == ""
        assert replies.call_count == (1 if failed_turn == "followup" else 0)
        assert agent.last_agent_error() == (
            "cli_timeout_after_70s" if timed_out else "cli_exit_17: gateway unavailable"
        )


@pytest.mark.parametrize("followup", [False, True])
@pytest.mark.parametrize("gateway", [False, True])
@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        ({"aborted": True}, "cli_turn_aborted"),
        ({"stopReason": "aborted"}, "cli_turn_aborted"),
        ({"stopReason": "length"}, "cli_turn_length"),
        ({"stopReason": "toolUse"}, "cli_turn_toolUse"),
        ({"stopReason": "error"}, "cli_turn_error"),
        ({"error": {"kind": "context_overflow"}}, "cli_turn_error"),
        ({"aborted": False, "stopReason": "stop", "error": None}, ""),
    ],
)
def test_zero_exit_respects_cli_outcome(
    tmp_path, monkeypatch, followup, gateway, outcome, error
):
    task = tmp_path / "task.yaml"
    task.write_text("task_id: C01\nprompt: Question\n", encoding="utf-8")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(sessions))
    transcript = sessions / "selected.jsonl"
    row = {"type": "message", "message": {"role": "assistant", "content": []}}
    if followup:
        transcript.write_text(json.dumps(row) + "\n", encoding="utf-8")

    def local_open(path, *args, **kwargs):
        path = Path(path)
        if path.parent == Path("/tmp"):
            path = tmp_path / path.name
        return open(path, *args, **kwargs)

    def cli(cmd, *, stdout, **kwargs):
        # Even an aborted command can write to the requested transcript.
        with transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row) + "\n")
        reply = {"meta": {**outcome, "agentMeta": {"sessionId": "selected"}}}
        json.dump({"result": reply} if gateway else reply, stdout)
        return SimpleNamespace(returncode=0, communicate=lambda **kw: None)

    monkeypatch.setattr(agent, "open", local_open, raising=False)
    monkeypatch.setattr(agent.subprocess, "Popen", cli)
    monkeypatch.setattr(agent, "_terminate_process_group", lambda proc: None)
    if followup:
        result = agent._run_agent_continue("selected", "next", 5)
    else:
        result = agent.run_agent("selected", str(task), 5)

    assert len(transcript.read_text(encoding="utf-8").splitlines()) == (
        2 if followup else 1
    )
    assert result == ("" if error else str(transcript))
    assert agent.last_agent_error() == error
