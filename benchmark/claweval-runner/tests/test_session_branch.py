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

"""Replay append-only OpenClaw transcript rewrites across ClawEval readers."""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from compare_session_trace_tokens import session_totals, trace_totals
from prompt_task import _parse_assistant_response

from ce_runner import agent
from ce_runner.session_trace_converter import convert_session_to_trace


def message(
    key: str, parent: str | None, role: str, content: str | list, **extra: object
) -> dict:
    return {
        "type": "message",
        "id": key,
        "parentId": parent,
        "message": {"role": role, "content": content, **extra},
    }


def write(path: Path, *events: dict) -> None:
    header = {"type": "session", "version": 3, "id": "session"}
    path.write_text("\n".join(map(json.dumps, [header, *events])), encoding="utf-8-sig")


@pytest.mark.parametrize("session_id", ["new", "session"])
@pytest.mark.parametrize("linked", [False, True])
def test_live_dialogue_discards_a_reply_before_a_second_session(
    tmp_path: Path, session_id: str, linked: bool
) -> None:
    session = tmp_path / "session.jsonl"
    reply = message("a", None, "assistant", "previous reply")
    if not linked:
        del reply["parentId"]
    write(session, reply)
    path = str(session)
    assert _parse_assistant_response(path) == "previous reply"
    assert agent._get_last_assistant_has_tool_calls(path) is False

    write(session, reply, {"type": "session", "id": session_id})
    assert _parse_assistant_response(path) == ""
    assert agent._get_last_assistant_has_tool_calls(path) is None
    assert agent._build_conversation_for_user_agent(path) == []


@pytest.mark.parametrize("linked", [False, True])
def test_live_reply_cannot_precede_the_first_header(tmp_path: Path, linked: bool) -> None:
    session = tmp_path / "session.jsonl"
    reply = message("a", None, "assistant", "previous reply")
    if not linked:
        del reply["parentId"]
    header = {"type": "session", "id": "new"}
    path = str(session)
    session.write_text(json.dumps(reply), encoding="utf-8")
    assert _parse_assistant_response(path) == "previous reply"
    session.write_text("\n".join(map(json.dumps, [reply, header])), encoding="utf-8")
    assert _parse_assistant_response(path) == ""
    assert agent._get_last_assistant_has_tool_calls(path) is None
    assert agent._build_conversation_for_user_agent(path) == []


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("middle", [False, True])
def test_damaged_object_invalidates_live_history(tmp_path: Path, linked: bool, middle: bool) -> None:
    session = tmp_path / "session.jsonl"
    reply = message("a", None, "assistant", "previous answer")
    if not linked:
        del reply["parentId"]
    prefix = "diagnostic\n\n" + json.dumps(reply)
    session.write_text(prefix, encoding="utf-8-sig")
    path = str(session)
    assert _parse_assistant_response(path) == "previous answer"

    damaged = '  {"type":"message","message":{"role":"user","content":"private"}'
    later = message("b", "a", "assistant", "later") if linked else reply
    suffix = "\n" + json.dumps(later) if middle else ""
    session.write_text(prefix + "\n" + damaged + suffix, encoding="utf-8-sig")
    assert _parse_assistant_response(path) == ""
    assert agent._get_last_assistant_has_tool_calls(path) is None
    assert agent._build_conversation_for_user_agent(path) == []
    with pytest.raises(ValueError, match="Invalid session JSON object at line 4") as error:
        list(agent.session_order.dialogue_messages(path))
    assert "private" not in str(error.value)


def test_decoder_limit_cannot_restore_the_previous_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = tmp_path / "session.jsonl"
    session.write_text(
        '{"message":{"role":"assistant","content":"old"}}\n'
        '{"message":{"role":"user","content":"revise","extra":[[]]}}',
        encoding="utf-8",
    )
    path = str(session)
    assert agent._build_conversation_for_user_agent(path) == [
        {"role": "assistant", "text": "old"},
        {"role": "user", "text": "revise"},
    ]

    # A fixed JSON nesting depth can succeed on some Python builds.
    decode = agent.session_order.decode_event

    def limited_decode(line: str, line_number: int) -> object:
        if line_number == 2:
            raise RecursionError("decoder limit")
        return decode(line, line_number)

    monkeypatch.setattr(agent.session_order, "decode_event", limited_decode)
    assert _parse_assistant_response(path) == ""
    assert agent._build_conversation_for_user_agent(path) == []
    with pytest.raises(
        agent.session_order.InvalidHistory, match="Invalid session JSON object at line 2"
    ):
        list(agent.session_order.dialogue_messages(path))


def test_late_header_preserves_previous_trace(tmp_path: Path) -> None:
    session, trace = tmp_path / "session.jsonl", tmp_path / "trace.jsonl"
    header = {"type": "session", "id": "new"}
    reply = {"type": "message", "message": {"role": "assistant", "content": "old"}}
    metadata = {**reply, "type": "custom"}
    session.write_text("\n".join(map(json.dumps, [metadata, header, reply])), encoding="utf-8")
    convert_session_to_trace(str(session), {"task_id": "T001"}, str(trace))
    saved = trace.read_bytes()
    session.write_text("\n".join(map(json.dumps, [reply, header])), encoding="utf-8")
    with pytest.raises(ValueError, match="session header at line 2"):
        convert_session_to_trace(str(session), {"task_id": "T001"}, str(trace))
    assert trace.read_bytes() == saved


def test_rewritten_suffix_counts_once_across_readers(tmp_path: Path) -> None:
    session, trace = tmp_path / "session.jsonl", tmp_path / "trace.jsonl"
    usage = {"input": 10, "output": 2, "totalTokens": 12}
    call = [{"type": "toolCall", "name": "read", "id": "a", "arguments": {}}]
    second = [dict(call[0], id="b")]
    write(
        session,
        message("u", None, "user", "question"),
        message("a", "u", "assistant", call, usage=usage),
        message("old", "a", "toolResult", "oversized", toolCallId="a"),
        message("old-b", "old", "assistant", second, usage=usage),
        message("old-result", "old-b", "toolResult", "data", toolCallId="b"),
        message("old-text", "old-result", "assistant", "superseded", usage=usage),
        message("short", "a", "toolResult", "truncated", toolCallId="a"),
        {"type": "custom", "id": "meta", "parentId": "short"},
        message("b", "meta", "assistant", second, usage=usage),
        message("result", "b", "toolResult", "data", toolCallId="b"),
        message("end", "result", "assistant", "answer", usage=usage),
        {"type": "session_info", "id": "info", "parentId": "end"},
    )
    original = session.read_bytes()
    convert_session_to_trace(str(session), {"task_id": "T001"}, str(trace))
    events = list(map(json.loads, trace.read_text().splitlines()))
    calls = [e for e in events if e["type"] == "tool_dispatch"]
    assert {e["tool_use_id"]: e["response_body"] for e in calls} == {
        "a": "truncated",
        "b": "data",
    }
    assert len(calls) == 2
    assert events[-1]["final_text"] == "answer"
    for totals in (session_totals(session), trace_totals(trace)):
        assert totals["has_usage_evidence"]
        assert (totals["assistants"], totals["input"], totals["output"]) == (3, 30, 6)
    assert agent._build_conversation_for_user_agent(str(session)) == [
        {"role": "user", "text": "question"},
        {"role": "assistant", "text": "answer"},
    ]
    assert session.read_bytes() == original


def test_leaf_can_return_to_an_earlier_turn(tmp_path: Path) -> None:
    session = tmp_path / "session.jsonl"
    write(
        session,
        message("user", None, "user", "question"),
        message("a", "user", "assistant", "active"),
        message("abandoned", "a", "assistant", "stale", stopReason="error"),
        {"type": "custom", "id": "leaf", "parentId": "a"},
    )
    assert _parse_assistant_response(str(session)) == "active"
    assert agent._get_last_assistant_has_tool_calls(str(session)) is False


@pytest.mark.parametrize(
    "bad",
    [
        {"id": "a", "parentId": "a"},
        {"id": "b", "parentId": "missing"},
        {"id": "b"},
        {"parentId": "a"},
    ],
)
def test_invalid_links_never_publish_a_grade(tmp_path: Path, bad: dict) -> None:
    session, trace = tmp_path / "session.jsonl", tmp_path / "trace.jsonl"
    write(session, message("a", None, "assistant", "draft"), {"type": "custom", **bad})
    trace.write_text("previous")
    with pytest.raises(ValueError, match="session"):
        convert_session_to_trace(str(session), {"task_id": "T001"}, str(trace))
    assert trace.read_text() == "previous"
    assert not session_totals(session)["has_usage_evidence"]
    assert _parse_assistant_response(str(session)) == ""


def test_new_root_retains_distinct_identical_retries(tmp_path: Path) -> None:
    session = tmp_path / "session.jsonl"
    usage = {"input": 3, "output": 2}
    write(
        session,
        message("old", None, "assistant", "discarded", usage=usage),
        message("fresh", None, "user", "retry"),
        message("a", "fresh", "assistant", "same", usage=usage),
        message("b", "a", "assistant", "same", usage=usage),
    )
    assert session_totals(session)["assistants"] == 2
    assert [
        m["text"] for m in agent._build_conversation_for_user_agent(str(session))
    ] == ["retry", "same", "same"]


def test_mixed_log_cannot_restore_an_earlier_answer(tmp_path: Path) -> None:
    session = tmp_path / "session.jsonl"
    write(
        session,
        {"type": "message", "message": {"role": "assistant", "content": "stale"}},
        message("new", None, "user", "question"),
    )
    assert _parse_assistant_response(str(session)) == ""
    assert agent._build_conversation_for_user_agent(str(session)) == []
