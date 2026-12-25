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

"""Multi-round evaluation must keep the transcript returned by OpenClaw."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from ce_runner import agent
from ce_runner.session_trace_converter import convert_session_to_trace


def append_message(path, role, text):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                {
                    "type": "message",
                    "message": {
                        "role": role,
                        "content": [{"type": "text", "text": text}],
                    },
                }
            )
            + "\n"
        )


@pytest.mark.parametrize(
    "first_turn", ["cli-requested", "cli-returned", "cli-custom", "http-image"]
)
def test_dialogue_followups_and_final_trace_use_the_first_turn_session(
    tmp_path, monkeypatch, first_turn
):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    trial_id = "trial-local"
    gateway_id = trial_id if first_turn == "cli-requested" else "actual-gateway-id"
    task = tmp_path / "task.yaml"
    (tmp_path / "chart.png").write_bytes(b"fixture")
    task.write_text(
        "task_id: C001\nprompt:\n  text: Read the chart\n"
        + ("  attachments: [chart.png]\n" if first_turn == "http-image" else "")
        + "user_agent:\n  enabled: true\n  max_rounds: 2\n",
        encoding="utf-8",
    )
    config = tmp_path / "gateway.json"
    config.write_text(
        '{"gateway":{"port":1,"auth":{"token":"offline"}}}', encoding="utf-8"
    )
    monkeypatch.setattr(agent, "OPENCLAW_CONFIG", str(config))
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(sessions))
    original_open = open

    def local_open(path, *args, **kwargs):
        p = Path(path)
        if p.parent == Path("/tmp") and p.name.startswith("openclaw_agent"):
            path = tmp_path / p.name
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(agent, "open", local_open, raising=False)

    filename = "custom" if first_turn == "cli-custom" else gateway_id
    transcript = sessions / f"{filename}.jsonl"

    def first_session():
        if first_turn == "cli-custom":
            header = {"type": "session", "version": 3, "id": gateway_id}
            transcript.write_text(json.dumps(header) + "\n", encoding="utf-8")
        append_message(transcript, "user", "Read the chart")
        append_message(transcript, "assistant", "Which column?")

    def http_first(request):
        assert (
            json.loads(request.content)["messages"][0]["content"][1]["type"]
            == "image_url"
        )
        first_session()
        (sessions / "sessions.json").write_text(
            json.dumps(
                {"agent:main:openai:request": {"sessionId": gateway_id, "updatedAt": 1}}
            ),
            encoding="utf-8",
        )
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    real_client = httpx.Client
    monkeypatch.setattr(
        agent.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(http_first), **kw),
    )
    continued = []

    def cli(cmd, *, stdout, **kwargs):
        sid = cmd[cmd.index("--session-id") + 1]
        msg = cmd[cmd.index("--message") + 1]
        if msg.startswith("[user_agent]"):
            continued.append(sid)
            assert sid == gateway_id
            append_message(transcript, "user", msg)
            append_message(transcript, "assistant", "Friday")
        else:
            first_session()
            sid = gateway_id
        json.dump({"result": {"meta": {"agentMeta": {"sessionId": sid}}}}, stdout)
        return SimpleNamespace(returncode=0, communicate=lambda **kw: None)

    monkeypatch.setattr(agent.subprocess, "Popen", cli)
    monkeypatch.setattr(agent, "_terminate_process_group", lambda proc: None)
    replies = Mock(side_effect=["The last column.", None])
    monkeypatch.setattr(agent, "_call_user_agent_llm", replies)
    result = agent.run_agent_with_user_agent(trial_id, str(task), 10, {})

    trace = tmp_path / "graded-input.jsonl"
    convert_session_to_trace(
        result, {"task_id": "C001"}, str(trace), preloaded_audit_data={}
    )
    texts = [
        event["message"]["content"][0]["text"]
        for event in map(json.loads, trace.read_text(encoding="utf-8").splitlines())
        if event["type"] == "message"
    ]
    assert texts == [
        "Read the chart",
        "Which column?",
        "[user_agent]\nThe last column.",
        "Friday",
    ]
    assert continued == [gateway_id]
    assert Path(result) == transcript
    assert (tmp_path / f"openclaw_agent_result_{trial_id}_cont.json").exists()


def test_missing_continuation_cannot_return_an_unrelated_transcript(
    tmp_path, monkeypatch
):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    append_message(sessions / "neighbor.jsonl", "assistant", "Another task's answer")
    monkeypatch.setattr(agent, "SESSIONS_DIR", str(sessions))
    monkeypatch.setattr(
        agent,
        "open",
        lambda p, *a, **kw: open(tmp_path / Path(p).name, *a, **kw),
        raising=False,
    )
    monkeypatch.setattr(
        agent.subprocess,
        "Popen",
        lambda *a, **kw: SimpleNamespace(returncode=0, communicate=lambda **kw: None),
    )
    monkeypatch.setattr(agent, "_terminate_process_group", lambda proc: None)
    result = agent._run_agent_continue("missing-session", "continue", 10)
    assert result == ""
    assert agent.last_agent_error() == "session_file_missing"


@pytest.mark.parametrize("reported", ["", "assigned", "historical", "new-id"])
def test_each_followup_needs_a_fresh_selected_transcript(
    tmp_path, monkeypatch, reported
):
    sessions = tmp_path / "worker"
    sessions.mkdir()
    selected = sessions / "assigned.jsonl"
    append_message(selected, "assistant", "Which column?")
    append_message(sessions / "historical.jsonl", "assistant", "Old answer")
    task = tmp_path / "task.yaml"
    task.write_text("user_agent: {enabled: true, max_rounds: 3}\n", encoding="utf-8")
    monkeypatch.setattr(agent, "_agent_sessions_dir", lambda _: str(sessions))
    monkeypatch.setattr(agent, "run_agent", lambda *a, **kw: str(selected))
    monkeypatch.setattr(agent, "_terminate_process_group", lambda proc: None)
    replies = Mock(side_effect=["First", "Second", None])
    monkeypatch.setattr(agent, "_call_user_agent_llm", replies)

    def local_open(path, *args, **kwargs):
        if Path(path).parent == Path("/tmp"):
            path = tmp_path / Path(path).name
        return open(path, *args, **kwargs)

    monkeypatch.setattr(agent, "open", local_open, raising=False)

    def cli(cmd, *, stdout, **kwargs):
        msg = cmd[cmd.index("--message") + 1]
        sid = "assigned" if msg.endswith("First") else reported
        if msg.endswith("First") or sid == "new-id":
            transcript = sessions / f"{sid}.jsonl"
            append_message(transcript, "user", msg)
            append_message(transcript, "assistant", "Recorded")
        else:
            append_message(sessions / "neighbor.jsonl", "assistant", "Unrelated")
        json.dump({"meta": {"agentMeta": {"sessionId": sid}}}, stdout)
        return SimpleNamespace(returncode=0, communicate=lambda **kw: None)

    monkeypatch.setattr(agent.subprocess, "Popen", cli)
    progress = agent.DialogueProgress()
    result = agent.run_agent_with_user_agent(
        "trial", str(task), 10, {}, agent_id="worker", progress=progress
    )
    if reported == "new-id":
        assert result == str(sessions / "new-id.jsonl")
        assert progress.rounds == 2 and progress.done
        assert replies.call_count == 3
    else:
        assert result == ""
        assert agent.last_agent_error() == "session_file_missing"
        assert progress.rounds == 1 and not progress.done
        assert replies.call_count == 2


@pytest.mark.parametrize(
    ("missing", "limit", "calls"),
    [
        ("empty", 2, 0),
        ("initial", 2, 0),
        ("blank", 2, 0),
        ("followup", 2, 1),
        ("followup", 1, 1),
        ("blank-followup", 1, 1),
        ("metadata", 2, 1),
        ("metadata", 1, 1),
        ("empty-row", 2, 1),
        ("copy", 2, 1),
    ],
)
def test_unanswered_turn_cannot_complete_dialogue(
    tmp_path, monkeypatch, missing, limit, calls
):
    monkeypatch.setattr(agent, "_tls", SimpleNamespace())
    task = tmp_path / "task.yaml"
    task.write_text(f"user_agent: {{enabled: true, max_rounds: {limit}}}\n")
    path = tmp_path / "trial.jsonl"
    path.touch()
    if missing != "empty":
        append_message(path, "user", "Estimate the sample size")
    if missing == "blank":
        append_message(path, "assistant", "")
    if calls:
        append_message(path, "assistant", "Which baseline?")
    replies = Mock(side_effect=["Use 5 percent.", None])
    monkeypatch.setattr(agent, "run_agent", lambda *a, **kw: str(path))
    monkeypatch.setattr(agent, "_call_user_agent_llm", replies)

    def continue_run(session_id, message, *args, **kwargs):
        # These writes pass file freshness without advancing the dialogue.
        if missing == "metadata":
            with path.open("a", encoding="utf-8") as stream:
                stream.write('{"type":"model_change","modelId":"offline"}\n')
            return str(path)
        if missing == "copy":
            rotated = tmp_path / "rotated.jsonl"
            rotated.write_bytes(path.read_bytes())
            return str(rotated)
        if missing == "empty-row":
            append_message(path, "assistant", " ")
            return str(path)
        append_message(path, "user", message)
        if missing == "blank-followup":
            append_message(path, "assistant", " \n ")
        return str(path)

    monkeypatch.setattr(agent, "_run_agent_continue", continue_run)
    progress = agent.DialogueProgress()
    result = agent.run_agent_with_user_agent(
        "trial", str(task), 10, {}, progress=progress
    )
    assert result == ""
    assert agent.last_agent_error() == "dialogue_reply_missing"
    assert replies.call_count == calls
    assert not progress.done and progress.rounds == 0


@pytest.mark.parametrize(
    ("replies", "pending"),
    [
        ([""], None),
        ([[]], None),
        ([[{"type": "thinking", "thinking": "draft"}]], None),
        (["Answer", []], False),
        (["Answer", "  "], False),
        ([[{"type": "toolCall", "id": "one", "name": "lookup"}], []], True),
    ],
)
def test_empty_rows_do_not_answer_or_clear_the_current_turn(tmp_path, replies, pending):
    path = tmp_path / "trial.jsonl"
    append_message(path, "user", "Check the schedule")
    with path.open("a", encoding="utf-8") as stream:
        for content in replies:
            row = {
                "type": "message",
                "message": {"role": "assistant", "content": content},
            }
            stream.write(json.dumps(row) + "\n")
    assert agent._get_last_assistant_has_tool_calls(str(path)) is pending
    if pending is False:
        history = agent._build_conversation_for_user_agent(str(path))
        assert history[-1]["text"] == "Answer"


@pytest.mark.parametrize("answered", [False, True])
def test_dialogue_reply_follows_timestamp_order(tmp_path, monkeypatch, answered):
    monkeypatch.setattr(agent, "_tls", SimpleNamespace())
    task = tmp_path / "task.yaml"
    task.write_text("user_agent: {enabled: true, max_rounds: 1}\n")
    path = tmp_path / "trial.jsonl"
    roles = ["assistant", "user"] if answered else ["user", "assistant"]
    rows = [
        {
            "type": "message",
            "timestamp": f"2026-01-01T00:00:0{second}Z",
            "message": {"role": role, "content": "text"},
        }
        for role, second in zip(roles, [2, 1], strict=True)
    ]
    path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    monkeypatch.setattr(agent, "run_agent", lambda *a, **kw: str(path))
    replies = Mock(return_value=None)
    monkeypatch.setattr(agent, "_call_user_agent_llm", replies)
    progress = agent.DialogueProgress()
    result = agent.run_agent_with_user_agent(
        "trial", str(task), 10, {}, progress=progress
    )
    assert result == (str(path) if answered else "")
    assert replies.called is answered
    assert progress.done is answered
