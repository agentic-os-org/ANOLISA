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

"""Final answers retain the visible text from the last nonempty response."""

import json
from pathlib import Path

import pytest

from ce_runner.session_trace_converter import convert_session_to_trace


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        (
            [
                [{"type": "text", "text": "Earlier answer"}],
                [
                    {"type": "text", "text": "  Finding A"},
                    {"type": "thinking", "thinking": "private reasoning"},
                    {"type": "text", "text": "Finding B  "},
                ],
            ],
            "Finding A\nFinding B",
        ),
        (
            [
                [{"type": "text", "text": "Final answer"}],
                [{"type": "thinking", "thinking": "not an answer"}],
                [{"type": "text", "text": "  \n "}],
            ],
            "Final answer",
        ),
        (
            [[{"type": "text", "text": "first"}, {"type": "text", "text": ""},
              {"type": "text", "text": "third"}]],
            "first\n\nthird",
        ),
        ([[{"type": "thinking", "thinking": "not an answer"}]], ""),
        ([[{"type": "text", "text": " single response \n"}]], "single response"),
    ],
)
def test_final_text_uses_all_visible_blocks_of_last_nonempty_response(
    tmp_path: Path, messages: list[list[dict[str, str]]], expected: str
) -> None:
    session_path = tmp_path / "session.jsonl"
    output_path = tmp_path / "trace.jsonl"
    events = [
        {"type": "message", "message": {"role": "assistant", "content": content}}
        for content in messages
    ]
    session_path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")

    convert_session_to_trace(
        str(session_path), {"task_id": "T001", "tools": [], "services": []},
        str(output_path), preloaded_audit_data={},
    )

    trace = [json.loads(line) for line in output_path.read_text(encoding="utf-8").splitlines()]
    assert trace[-1]["type"] == "trace_end"
    assert trace[-1]["final_text"] == expected


@pytest.mark.parametrize("mixed", [False, True])
def test_message_milliseconds_order_replies_and_failed_turns(tmp_path: Path, mixed):
    from ce_runner import agent

    session = tmp_path / "session.jsonl"
    trace = tmp_path / "trace.jsonl"

    def row(text, millis):
        return {
            "type": "message",
            "message": {"role": "assistant", "content": text, "timestamp": millis},
        }

    reply = row("final", 1767225601020)
    draft = row("draft", 1767225601000)
    if mixed:
        # The envelope wins over the conflicting message timestamp.
        draft["timestamp"] = "2026-01-01T01:00:01+01:00"
        draft["message"]["timestamp"] += 40

    def convert():
        session.write_text("\n".join(map(json.dumps, [reply, draft])), encoding="utf-8")
        convert_session_to_trace(
            str(session), {"task_id": "T001"}, str(trace), preloaded_audit_data={}
        )

    convert()
    saved = trace.read_bytes()
    end = json.loads(saved.splitlines()[-1])
    assert end["final_text"] == "final"
    assert end["wall_time_s"] == 0.02
    history = agent._build_conversation_for_user_agent(str(session))
    assert [msg["text"] for msg in history] == ["draft", "final"]

    reply["message"]["stopReason"] = "length"
    with pytest.raises(ValueError, match="stopReason=length"):
        convert()
    assert trace.read_bytes() == saved
    with pytest.raises(agent.session_order.FailedTurn, match="length"):
        agent._get_last_assistant_has_tool_calls(str(session))


@pytest.mark.parametrize("reason", ["length", "error", "aborted", "toolUse"])
@pytest.mark.parametrize("timed", [True, False])
def test_blank_stop_cannot_clear_an_incomplete_turn(
    tmp_path: Path, reason: str, timed: bool
) -> None:
    def reply(text, stop, second):
        return {
            "type": "message",
            "timestamp": f"2026-01-01T00:00:0{second}Z" if timed else None,
            "message": {"role": "assistant", "content": text, "stopReason": stop},
        }

    session = tmp_path / "session.jsonl"
    trace = tmp_path / "trace.jsonl"
    trace.write_bytes(b"prior grade")

    def convert(rows):
        session.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        convert_session_to_trace(
            str(session), {"task_id": "T001"}, str(trace), preloaded_audit_data={}
        )

    failed = reply("Draft", reason, 1)
    blank = reply([{"type": "thinking", "thinking": "draft"}], "stop", 3)
    rows = [blank, failed] if timed else [failed, blank]
    with pytest.raises(ValueError, match=f"stopReason={reason}"):
        convert(rows)
    assert trace.read_bytes() == b"prior grade"
    convert([*rows, reply("Answer", "stop", 2)])
    assert json.loads(trace.read_bytes().splitlines()[-1])["final_text"] == "Answer"


@pytest.mark.parametrize("hour", ["06", "08"])
def test_replay_clock_cannot_change_the_final_turn(
    tmp_path: Path, monkeypatch, hour: str
) -> None:
    from ce_runner import session_trace_converter as converter

    monkeypatch.setattr(converter, "now_iso", lambda: f"2026-05-20T{hour}:00:00+00:00")
    session = tmp_path / "session.jsonl"
    trace = tmp_path / "trace.jsonl"

    def reply(text, reason="stop", timestamp=None):
        message = {"role": "assistant", "content": text, "stopReason": reason}
        if timestamp:
            message["timestamp"] = timestamp
        return {"type": "message", "message": message}

    def convert(*rows):
        session.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        convert_session_to_trace(
            str(session),
            {"task_id": "T001"},
            str(trace),
            preloaded_audit_data={"test": {}},
        )
        events = [json.loads(line) for line in trace.read_bytes().splitlines()]
        times = [converter._event_time(event["timestamp"]) for event in events]
        assert all(t is not None for t in times)
        assert times == sorted(times)
        return events

    stamp = "2026-05-20T07:00:00Z"
    complete = reply("answer", timestamp=stamp)
    events = convert(reply("draft"), complete)
    messages = [
        event["message"]["content"][0]["text"]
        for event in events
        if event["type"] == "message"
    ]
    assert messages == ["draft", "answer"]
    assert events[1]["timestamp"] == events[2]["timestamp"] == "2026-05-20T07:00:00+00:00"
    assert events[-1]["final_text"] == "answer"
    assert events[-2]["type"] == "audit_snapshot"
    assert convert(reply("", "error"), complete)[-1]["final_text"] == "answer"

    # A missing user timestamp also makes the whole dialogue use file order.
    later = reply("", "error", "2026-05-20T09:00:00Z")
    prompt = {"type": "message", "message": {"role": "user", "content": "retry"}}
    retry = convert(later, prompt, complete)
    assert retry[-1]["final_text"] == "answer"
    assert retry[-1]["wall_time_s"] == 7200
    assert session.read_text(encoding="utf-8").splitlines() == list(
        map(json.dumps, (later, prompt, complete))
    )

    saved = trace.read_bytes()
    # An undated header is not a gap in the dialogue.
    with pytest.raises(ValueError, match="stopReason=error"):
        convert({"type": "session"}, later, complete)
    assert trace.read_bytes() == saved
    for reason in ("error", "aborted", "toolUse"):
        with pytest.raises(ValueError, match=f"stopReason={reason}"):
            convert(reply("draft"), reply("", reason, stamp))
        assert trace.read_bytes() == saved


@pytest.mark.parametrize("reader", ["reply", "tools", "history"])
def test_linked_dialogue_does_not_retain_media_or_tool_inputs(
    tmp_path: Path, monkeypatch, reader: str
) -> None:
    import tracemalloc

    from ce_runner import agent

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import prompt_task

    session = tmp_path / "session.jsonl"
    payload = "A" * 16384
    tool = {"type": "toolCall", "name": "read", "arguments": {"data": payload}}
    draft = [{"type": "text", "text": "draft"}, {"type": "image", "data": payload}, tool]

    def entry(key, parent, role, content):
        event = {
            "type": "message",
            "id": key,
            "parentId": parent,
            "message": {"role": role, "content": content},
        }
        return json.dumps(event) + "\n"

    with session.open("w", encoding="utf-8") as stream:
        stream.write(entry("0", None, "user", "question"))
        for index in range(1, 257):
            stream.write(entry(str(index), str(index - 1), "assistant", draft))
        # A replacement suffix leaves all 256 drafts off the active path.
        answer = [{"type": "text", "text": "answer"}, tool]
        stream.write(entry("end", "0", "assistant", answer))

    call, expected = {
        "reply": (prompt_task._parse_assistant_response, "answer"),
        "tools": (agent._get_last_assistant_has_tool_calls, True),
        "history": (
            agent._build_conversation_for_user_agent,
            [
                {"role": "user", "text": "question"},
                {"role": "assistant", "text": "answer"},
            ],
        ),
    }[reader]
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        baseline = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        result = call(str(session))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if not tracing:
            tracemalloc.stop()
    assert result == expected
    # Retaining even one of the two payloads per event exceeds this bound.
    assert peak - baseline < session.stat().st_size // 3


def test_linked_dialogue_keeps_nested_times_and_full_reader(tmp_path: Path) -> None:
    from ce_runner import agent, session_order

    session = tmp_path / "session.jsonl"
    messages = [
        {
            "role": "assistant",
            "timestamp": 2000,
            "content": [
                {"type": "text", "text": "part one", "extra": "kept by default"},
                {"type": "image", "data": "original"},
                {"type": "text", "text": "part two"},
            ],
        },
        {"role": "assistant", "timestamp": 1000, "stopReason": "error", "content": "failed"},
    ]
    events = [
        {"type": "message", "id": str(i), "parentId": "0" if i else None, "message": msg}
        for i, msg in enumerate(messages)
    ]
    session.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    assert [msg for _, msg in session_order.dialogue_messages(str(session))] == messages
    assert session_order.latest_value(str(session), lambda msg: msg, None) == messages[0]
    assert agent._get_last_assistant_has_tool_calls(str(session)) is False
    assert agent._build_conversation_for_user_agent(str(session)) == [
        {"role": "assistant", "text": "part one\npart two"},
    ]


@pytest.mark.parametrize("linked", [False, True])
def test_legacy_reply_replaces_draft_only_on_active_branch(tmp_path: Path, linked: bool):
    from ce_runner import agent

    session = tmp_path / "trial.session.jsonl"
    trace = tmp_path / "trial.jsonl"

    def reply(text, tokens):
        return {"role": "assistant", "content": text, "usage": {"input": tokens, "output": 3}}

    events = [{"type": "message", "message": reply("draft", 10)}]
    if linked:
        events[0].update(id="root", parentId=None)
        events.append({"id": "discarded", "parentId": "root", "message": reply("old", 50)})
    events.append({"message": reply("correction", 17)})
    for kind in ("custom", None, ""):
        events.append({"type": kind, "message": reply("quoted", 99)})
    if linked:
        parent = "root"
        for i, event in enumerate(events[2:]):
            event.update(id=str(i), parentId=parent)
            parent = str(i)
    session.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")

    convert_session_to_trace(str(session), {"task_id": "T001"}, str(trace), preloaded_audit_data={})
    end = json.loads(trace.read_bytes().splitlines()[-1])
    assert end["final_text"] == "correction"
    assert end["total_turns"] == 2
    assert (end["input_tokens"], end["output_tokens"]) == (27, 6)
    history = agent._build_conversation_for_user_agent(str(session))
    assert [msg["text"] for msg in history] == ["draft", "correction"]


@pytest.mark.parametrize("pending", [False, True])
def test_legacy_turn_cannot_certify_an_earlier_answer(tmp_path: Path, pending: bool):
    from ce_runner import agent

    session = tmp_path / "trial.session.jsonl"
    trace = tmp_path / "trial.jsonl"
    trace.write_bytes(b"previous trace")
    draft = {"type": "message", "message": {"role": "assistant", "content": "draft"}}
    if pending:
        last = {"role": "user", "content": "Please revise"}
        reason = "unanswered user follow-up"
    else:
        last = {"role": "assistant", "content": "partial", "stopReason": "error"}
        reason = "stopReason=error"
    session.write_text(json.dumps(draft) + "\n" + json.dumps({"message": last}), encoding="utf-8")

    with pytest.raises(ValueError, match=reason):
        convert_session_to_trace(
            str(session), {"task_id": "T001"}, str(trace), preloaded_audit_data={}
        )
    assert trace.read_bytes() == b"previous trace"
    if pending:
        assert agent._get_last_assistant_has_tool_calls(str(session)) is None
    else:
        with pytest.raises(agent.session_order.FailedTurn, match="error"):
            agent._get_last_assistant_has_tool_calls(str(session))
