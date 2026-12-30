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

"""Interrupted tool attempts remain visible alongside completed dispatches."""

import json
from pathlib import Path
from typing import Any

import pytest

from ce_runner.session_trace_converter import convert_session_to_trace


@pytest.mark.parametrize("is_exec", [False, True])
def test_unanswered_call_is_recorded_as_failed(tmp_path: Path, is_exec: bool) -> None:
    call = {
        "type": "toolCall",
        "id": "pending-1",
        "name": "exec" if is_exec else "lookup",
        "arguments": {"command": "mcporter call lookup account:42"}
        if is_exec
        else {"account": 42},
    }
    events, metadata = _convert(tmp_path, [_message("assistant", [call], 0)])
    dispatches = [event for event in events if event["type"] == "tool_dispatch"]
    assert len(dispatches) == (2 if is_exec else 1)
    assert metadata["tool_dispatches"] == len(dispatches)
    assert all(event["response_status"] == 500 for event in dispatches)
    assert all(event["response_body"] == "" for event in dispatches)
    assert all(
        event["timestamp"] == "2026-01-01T10:00:00+00:00" for event in dispatches
    )
    assert events[-1]["total_turns"] == 1


def test_mixed_calls_preserve_completed_result_and_pending_failure(
    tmp_path: Path,
) -> None:
    calls = [
        {
            "type": "toolCall",
            "id": name,
            "name": "lookup",
            "arguments": {"account": index},
        }
        for index, name in enumerate(["completed", "pending-a", "pending-b"])
    ]
    result = _message("toolResult", [{"type": "text", "text": "found"}], 1)
    result["message"]["toolCallId"] = "completed"
    events, metadata = _convert(tmp_path, [_message("assistant", calls, 0), result])
    dispatches = {
        event["tool_use_id"]: event
        for event in events
        if event["type"] == "tool_dispatch"
    }
    assert set(dispatches) == {"completed", "pending-a", "pending-b"}
    assert dispatches["completed"]["response_status"] == 200
    assert dispatches["completed"]["response_body"] == "found"
    assert dispatches["pending-a"]["response_status"] == 500
    assert dispatches["pending-b"]["request_body"] == {"account": 2}
    assert metadata["tool_dispatches"] == 3


def test_pending_dispatch_uses_call_position_before_later_final_answer(
    tmp_path: Path,
) -> None:
    call = {"type": "toolCall", "id": "pending", "name": "lookup", "arguments": {}}
    events, _ = _convert(
        tmp_path,
        [
            _message("assistant", [call], 0),
            _message("assistant", [{"type": "text", "text": "Final answer"}], 2),
        ],
    )
    body = [event for event in events if event["type"] in {"message", "tool_dispatch"}]
    assert [event["type"] for event in body] == ["message", "tool_dispatch", "message"]
    assert events[-1]["final_text"] == "Final answer"


@pytest.mark.parametrize("mcporter", [False, True])
@pytest.mark.parametrize("case", ["ordered", "reversed", "missing", "early"])
def test_dispatches_follow_tool_use_order_on_timestamp_ties(
    tmp_path: Path, mcporter: bool, case: str
) -> None:
    def call(key: str) -> dict[str, Any]:
        args = (
            {"command": f"mcporter call lookup query:{key}"}
            if mcporter
            else {"query": key}
        )
        return {
            "type": "toolCall",
            "name": "exec" if mcporter else "lookup",
            "id": key,
            "arguments": args,
        }

    request = _message("assistant", [call("a"), call("b")], 0)
    failed = _message("toolResult", [{"type": "text", "text": "failed"}], 1)
    failed["message"].update(toolCallId="a", isError=True)
    found = _message("toolResult", [{"type": "text", "text": "found"}], 2)
    found["message"]["toolCallId"] = "b"
    rows = {
        "ordered": [request, failed, found],
        "reversed": [request, found, failed],
        "missing": [request, found],
        "early": [found, request, failed],
    }[case]

    events, meta = _convert(tmp_path, rows)
    calls = [e for e in events if e["type"] == "tool_dispatch"]
    assert meta["tool_dispatches"] == len(calls)
    assert [e["tool_use_id"] for e in calls] == (
        ["a", "mcporter_a", "b", "mcporter_b"] if mcporter else ["a", "b"]
    )
    assert [
        (e["request_body"]["query"], e["response_status"], e["response_body"])
        for e in calls
        if e["tool_name"] == "lookup"
    ] == [
        ("a", 500, "" if case == "missing" else "failed"),
        ("b", 200, "found"),
    ]


def test_completed_call_is_not_emitted_again_at_session_end(tmp_path: Path) -> None:
    call = {"type": "toolCall", "id": "completed", "name": "lookup", "arguments": {}}
    result = _message("toolResult", [{"type": "text", "text": "found"}], 1)
    result["message"]["toolCallId"] = "completed"
    events, metadata = _convert(tmp_path, [_message("assistant", [call], 0), result])
    dispatches = [event for event in events if event["type"] == "tool_dispatch"]
    assert len(dispatches) == metadata["tool_dispatches"] == 1
    assert dispatches[0]["response_status"] == 200


@pytest.mark.parametrize("is_exec", [False, True])
@pytest.mark.parametrize("is_error", [False, True])
def test_result_stored_before_call_keeps_its_body_and_status(
    tmp_path: Path, is_exec: bool, is_error: bool
) -> None:
    call = {
        "type": "toolCall",
        "id": "read",
        "name": "exec" if is_exec else "lookup",
        "arguments": {"command": "mcporter call lookup account:42"} if is_exec else {},
    }
    request = _message("assistant", [call], 0)
    result = _message("toolResult", [{"type": "text", "text": "reply"}], 1)
    result["message"].update(toolCallId="read", isError=is_error)
    # Lexical order reverses this pair and microsecond precision ties it.
    request["timestamp"] = "2026-01-01T10:00:00.0000001Z"
    result.pop("timestamp")
    result["message"]["timestamp"] = "2026-01-01T05:00:00.0000002-05:00"

    events, metadata = _convert(tmp_path, [result, request])
    dispatches = [e for e in events if e["type"] == "tool_dispatch"]
    assert len(dispatches) == metadata["tool_dispatches"] == (2 if is_exec else 1)
    assert all(d["response_body"] == "reply" for d in dispatches)
    assert all(d["response_status"] == (500 if is_error else 200) for d in dispatches)
    assert [e["message"]["role"] for e in events if e["type"] == "message"] == [
        "assistant",
        "user",
    ]


@pytest.mark.parametrize("when", ["2026-01-01T10:00:00Z", "2026-01-01T10:00:01Z", ""])
def test_earlier_or_undated_orphan_cannot_answer_a_later_call(
    tmp_path: Path, when: str
) -> None:
    result = _message("toolResult", [{"type": "text", "text": "old"}], 0)
    result["timestamp"] = when
    result["message"]["toolCallId"] = "same"
    call = {"type": "toolCall", "id": "same", "name": "lookup", "arguments": {}}
    events, _ = _convert(tmp_path, [result, _message("assistant", [call], 1)])
    (dispatch,) = [event for event in events if event["type"] == "tool_dispatch"]
    assert dispatch["response_status"] == 500
    assert dispatch["response_body"] == ""


def test_reordered_parallel_results_remain_bound_to_their_calls(tmp_path: Path) -> None:
    calls = [
        {"type": "toolCall", "id": key, "name": "lookup", "arguments": {}}
        for key in ("first", "second", "missing")
    ]
    replies = []
    for key in ("second", "first"):
        reply = _message("toolResult", [{"type": "text", "text": key}], 2)
        reply["message"].update(toolCallId=key, isError=key == "first")
        replies.append(reply)
    events, meta = _convert(tmp_path, [*replies, _message("assistant", calls, 1)])
    assert meta["tool_dispatches"] == 3
    assert {
        e["tool_use_id"]: (e["response_status"], e["response_body"])
        for e in events
        if e["type"] == "tool_dispatch"
    } == {"first": (500, "first"), "second": (200, "second"), "missing": (500, "")}


@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("other", ["list", None])
def test_single_call_prefers_its_named_reply(
    tmp_path: Path, early: bool, failed: bool, other: str | None
) -> None:
    call = {"type": "toolCall", "id": "x", "name": "lookup", "arguments": {}}
    request = _message("assistant", [call], 1)
    orphan = _message("toolResult", [{"type": "text", "text": "inbox"}], 2)
    orphan["message"].update(toolCallId="x", isError=not failed)
    if other:
        orphan["message"]["toolName"] = other
    actual = _message("toolResult", [{"type": "text", "text": "read"}], 3)
    actual["message"].update(toolCallId="x", toolName="lookup", isError=failed)
    rows = [actual, request, orphan] if early else [request, orphan, actual]

    events, meta = _convert(tmp_path, rows)
    assert meta["tool_dispatches"] == 1
    assert len([e for e in events if e["type"] == "message"]) == 3
    (dispatch,) = [e for e in events if e["type"] == "tool_dispatch"]
    assert dispatch["response_status"] == (500 if failed else 200)
    assert dispatch["response_body"] == "read"


@pytest.mark.parametrize("other", ["list", None])
def test_same_time_reply_before_request_cannot_be_replaced(tmp_path: Path, other: str | None) -> None:
    exact = _message("toolResult", [{"type": "text", "text": "read"}], 1)
    exact["message"].update(toolCallId="x", toolName="lookup")
    call = {"type": "toolCall", "id": "x", "name": "lookup", "arguments": {}}
    stray = _message("toolResult", [{"type": "text", "text": "unrelated"}], 2)
    stray["message"]["toolCallId"] = "x"
    if other:
        stray["message"]["toolName"] = other

    events, _ = _convert(tmp_path, [exact, _message("assistant", [call], 1), stray])
    assert len([e for e in events if e["type"] == "message"]) == 3
    (dispatch,) = [e for e in events if e["type"] == "tool_dispatch"]
    assert dispatch["response_status"] == 500
    assert dispatch["response_body"] == ""


@pytest.mark.parametrize("other", ["list", None])
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("order", ["after", "split", "first"])
def test_repeated_named_result_keeps_its_dispatch(
    tmp_path: Path, other: str | None, failed: bool, order: str
) -> None:
    call = {"type": "toolCall", "id": "x", "name": "lookup", "arguments": {}}
    request = _message("assistant", [call], 1)
    stray = _message("toolResult", [{"type": "text", "text": "inbox"}], 2)
    stray["message"].update(toolCallId="x", isError=not failed)
    if other:
        stray["message"]["toolName"] = other
    exact = _message("toolResult", [{"type": "text", "text": "read"}], 3)
    exact["message"].update(toolCallId="x", toolName="lookup", isError=failed)
    rows = {
        "after": [request, stray, exact, exact],
        "split": [exact, request, stray, exact],
        "first": [request, exact, stray, exact],
    }[order]

    events, meta = _convert(tmp_path, rows)
    assert meta["tool_dispatches"] == 1
    assert len([e for e in events if e["type"] == "message"]) == len(rows)
    (dispatch,) = [e for e in events if e["type"] == "tool_dispatch"]
    assert dispatch["response_body"] == "read"
    assert dispatch["response_status"] == (500 if failed else 200)


@pytest.mark.parametrize("copies", [1, 2])
def test_older_named_result_does_not_block_a_legacy_reply(
    tmp_path: Path, copies: int
) -> None:
    old = _message("toolResult", [{"type": "text", "text": "old"}], 0)
    old["message"].update(toolCallId="x", toolName="lookup", isError=True)
    call = {"type": "toolCall", "id": "x", "name": "lookup", "arguments": {}}
    reply = _message("toolResult", [{"type": "text", "text": "current"}], 2)
    reply["message"]["toolCallId"] = "x"

    rows = [old] * copies + [_message("assistant", [call], 1), reply]
    events, _ = _convert(tmp_path, rows)
    (dispatch,) = [e for e in events if e["type"] == "tool_dispatch"]
    assert dispatch["response_status"] == 200
    assert dispatch["response_body"] == "current"


def test_unrelated_success_cannot_credit_a_failed_mcporter_call(tmp_path: Path) -> None:
    call = {
        "type": "toolCall",
        "id": "x",
        "name": "exec",
        "arguments": {"command": "mcporter call lookup account:42"},
    }
    other = _message("toolResult", [{"type": "text", "text": "ok"}], 1)
    other["message"].update(toolCallId="x", toolName="list")
    reply = _message("toolResult", [{"type": "text", "text": "offline"}], 2)
    reply["message"].update(toolCallId="x", toolName="exec", isError=True)

    events, _ = _convert(tmp_path, [_message("assistant", [call], 0), other, reply])
    assert [
        (e["tool_name"], e["response_status"], e["response_body"])
        for e in events if e["type"] == "tool_dispatch"
    ] == [("exec", 500, "offline"), ("lookup", 500, "offline")]


def test_orphan_cannot_displace_an_existing_match(tmp_path: Path) -> None:
    orphan = _message("toolResult", [{"type": "text", "text": "old"}], 3)
    result = _message("toolResult", [{"type": "text", "text": "actual"}], 2)
    orphan["message"]["toolCallId"] = result["message"]["toolCallId"] = "read"
    call = {"type": "toolCall", "id": "read", "name": "lookup", "arguments": {}}
    events, _ = _convert(tmp_path, [orphan, _message("assistant", [call], 1), result])
    (dispatch,) = [event for event in events if event["type"] == "tool_dispatch"]
    assert dispatch["response_body"] == "actual"


@pytest.mark.parametrize("layout", ["before", "between", "both", "separate"])
def test_early_named_reply_cannot_credit_a_different_tool(
    tmp_path: Path, layout: str
) -> None:
    call = {"type": "toolCall", "id": "x", "name": "lookup", "arguments": {}}
    listing = dict(call, name="list")
    first = _message("assistant", [call], 0)
    second = _message("assistant", [listing], 1)
    group = _message("assistant", [call, listing], 0)
    success = _message("toolResult", [{"type": "text", "text": "inbox"}], 2)
    success["message"].update(toolCallId="x", toolName="list")
    failed = _message("toolResult", [{"type": "text", "text": "offline"}], 3)
    failed["message"].update(toolCallId="x", toolName="lookup", isError=True)
    rows = {
        "before": [success, group, failed],
        "between": [first, success, second, failed],
        "both": [failed, success, group],
        "separate": [success, failed, first, second],
    }[layout]
    events, meta = _convert(tmp_path, rows)
    assert meta["tool_dispatches"] == 2
    assert [
        (e["tool_name"], e["response_status"], e["response_body"])
        for e in events
        if e["type"] == "tool_dispatch"
    ] == [("lookup", 500, "offline"), ("list", 200, "inbox")]


@pytest.mark.parametrize("other", ["list", "lookup"])
@pytest.mark.parametrize("name", [None, "", "unrelated"])
def test_unnamed_result_after_both_requests_cannot_answer_the_first(
    tmp_path: Path, other: str, name: str | None
) -> None:
    call = {"type": "toolCall", "id": "x", "name": "lookup", "arguments": {}}
    early = _message("toolResult", [{"type": "text", "text": "inbox"}], 3)
    early["message"]["toolCallId"] = "x"
    if name is not None:
        early["message"]["toolName"] = name
    rows = [
        _message("assistant", [call], 0),
        early,
        _message("assistant", [dict(call, name=other)], 2),
    ]
    events, _ = _convert(tmp_path, rows)
    assert len([e for e in events if e["type"] == "message"]) == 3
    assert [
        (e["response_status"], e["response_body"])
        for e in events
        if e["type"] == "tool_dispatch"
    ] == [(500, ""), (500, "")]


@pytest.mark.parametrize("case", ["tie", "missing", "repeat", "duplicate"])
def test_unproven_early_result_does_not_answer_a_sibling(
    tmp_path: Path, case: str
) -> None:
    call = {"type": "toolCall", "id": "x", "name": "lookup", "arguments": {}}
    listing = dict(call, name="list")
    early = _message("toolResult", [{"type": "text", "text": "old"}], 2)
    early["message"].update(toolCallId="x", toolName="list")
    calls = [listing, listing] if case == "repeat" else [listing]
    rows = [_message("assistant", [call], 0), early, _message("assistant", calls, 1)]
    if case == "tie":
        early["timestamp"] = rows[-1]["timestamp"]
    if case == "missing":
        del early["timestamp"]
    if case == "duplicate":
        actual = _message("toolResult", [{"type": "text", "text": "new"}], 3)
        actual["message"].update(toolCallId="x", toolName="list")
        rows.append(actual)
    events, _ = _convert(tmp_path, rows)
    assert len([e for e in events if e["type"] == "message"]) == len(rows)
    bodies = [e["response_body"] for e in events if e["type"] == "tool_dispatch"]
    assert bodies == (["", "new"] if case == "duplicate" else [""] * (1 + len(calls)))


@pytest.mark.parametrize(
    "order", ["list-first", "read-first", "missing", "duplicate", "clock-skew"]
)
def test_overlapping_id_keeps_each_tools_result(tmp_path: Path, order: str) -> None:
    calls = [
        {"type": "toolCall", "id": "shared", "name": name, "arguments": {"n": i}}
        for i, name in enumerate(["list", "ce-mock-T001__lookup"])
    ]
    listing = _message("toolResult", [{"type": "text", "text": "inbox"}], 1)
    listing["message"].update(toolCallId="shared", toolName="list")
    read = _message("toolResult", [{"type": "text", "text": "unavailable"}], 2)
    read["message"].update(
        toolCallId="shared",
        toolName="ce-mock-T001__lookup",
        isError=False,
        details={
            "status": "error",
            "mcpServer": "ce-mock-T001",
            "mcpTool": "lookup",
            "structuredContent": {"clawEvalStatus": 503},
        },
    )
    replies = {
        "list-first": [listing, read],
        "read-first": [read, listing],
        "missing": [listing],
        "duplicate": [listing, listing, read],
        "clock-skew": [listing, read],
    }[order]
    # Finishing the first call cannot turn its pending sibling into a new use.
    rows = [_message("assistant", calls, 3 if order == "clock-skew" else 0), *replies]
    expected = {
        "list": ({"n": 0}, 200, "inbox"),
        "lookup": ({"n": 1}, 503, "unavailable"),
    }
    if order == "missing":
        expected["lookup"] = ({"n": 1}, 500, "")
    if order == "duplicate":
        # Once both replies arrive, a later call can reuse the ID on its own.
        rows.append(_message("assistant", [dict(calls[0], name="next")], 3))
        reply = _message("toolResult", [{"type": "text", "text": "done"}], 4)
        reply["message"]["toolCallId"] = "shared"
        rows.append(reply)
        expected["next"] = ({"n": 0}, 200, "done")
    events, meta = _convert(tmp_path, rows)
    assert meta["tool_dispatches"] == len(expected)
    assert {
        e["tool_name"]: (e["request_body"], e["response_status"], e["response_body"])
        for e in events
        if e["type"] == "tool_dispatch"
    } == expected


@pytest.mark.parametrize(
    "other, reply_name",
    [("lookup", "lookup"), ("list", ""), ("list", "other"), ("list", ["lookup"])],
)
def test_overlapping_id_does_not_guess_between_calls(
    tmp_path: Path, other: str, reply_name: object
) -> None:
    rows = [
        _message(
            "assistant",
            [{"type": "toolCall", "id": "x", "name": name, "arguments": {"n": i}}],
            i,
        )
        for i, name in enumerate(["lookup", other])
    ]
    reply = _message("toolResult", [{"type": "text", "text": "unknown"}], 2)
    reply["message"].update(toolCallId="x", toolName=reply_name)
    events, _ = _convert(tmp_path, [*rows, reply])
    assert [
        (e["request_body"], e["response_status"], e["response_body"])
        for e in events
        if e["type"] == "tool_dispatch"
    ] == [({"n": 0}, 500, ""), ({"n": 1}, 500, "")]


@pytest.mark.parametrize(
    "reply, status, body",
    [
        ("success", 200, "mail"),
        ("error", 500, "unavailable"),
        ("missing", 500, ""),
        ("unnamed", 200, "mail"),
    ],
)
def test_late_reply_after_sequential_id_reuse(
    tmp_path: Path, reply: str, status: int, body: str
) -> None:
    listing = {"type": "toolCall", "id": "x", "name": "list", "arguments": {}}
    read = dict(listing, name="lookup")
    old = _message("toolResult", [{"type": "text", "text": "inbox"}], 1)
    old["message"].update(toolCallId="x", toolName="list")
    rows = [
        _message("assistant", [listing], 0),
        old,
        _message("assistant", [read], 2),
        old,
    ]
    if reply != "missing":
        actual = _message("toolResult", [{"type": "text", "text": body}], 3)
        actual["message"].update(toolCallId="x", isError=reply == "error")
        if reply != "unnamed":
            actual["message"]["toolName"] = "lookup"
        rows.append(actual)

    events, meta = _convert(tmp_path, rows)
    assert len([e for e in events if e["type"] == "message"]) == len(rows)
    assert meta["tool_dispatches"] == 2
    assert [
        (e["tool_name"], e["response_status"], e["response_body"])
        for e in events
        if e["type"] == "tool_dispatch"
    ] == [("list", 200, "inbox"), ("lookup", status, body)]


@pytest.mark.parametrize(
    "outcome, status, body",
    [("success", 200, "second"), ("error", 500, "unavailable"), ("missing", 500, "")],
)
def test_replayed_result_predating_same_tool_reuse(
    tmp_path: Path, outcome: str, status: int, body: str
) -> None:
    call = {
        "type": "toolCall",
        "id": "x",
        "name": "lookup",
        "arguments": {"account": 1},
    }
    old = _message("toolResult", [{"type": "text", "text": "first"}], 1)
    old["message"].update(toolCallId="x", toolName="lookup")
    # The replay predates the new request by less than a microsecond.
    old["timestamp"] = "2026-01-01T10:00:01.0000001Z"
    request = _message("assistant", [dict(call, arguments={"account": 2})], 2)
    request.pop("timestamp")
    request["message"]["timestamp"] = "2026-01-01T05:00:01.0000002-05:00"
    rows = [_message("assistant", [call], 0), old, request, old]
    if outcome != "missing":
        reply = _message("toolResult", [{"type": "text", "text": body}], 3)
        reply["message"].update(
            toolCallId="x", toolName="lookup", isError=outcome == "error"
        )
        rows.append(reply)

    events, _ = _convert(tmp_path, rows)
    assert len([e for e in events if e["type"] == "message"]) == len(rows)
    assert [
        (e["request_body"]["account"], e["response_status"], e["response_body"])
        for e in events
        if e["type"] == "tool_dispatch"
    ] == [(1, 200, "first"), (2, status, body)]


@pytest.mark.parametrize("missing", [None, "call", "reply"])
def test_reused_id_keeps_file_order_for_tied_or_missing_times(
    tmp_path: Path, missing: str | None
) -> None:
    call = {"type": "toolCall", "id": "x", "name": "lookup", "arguments": {}}
    old = _message("toolResult", [{"type": "text", "text": "first"}], 1)
    request = _message("assistant", [call], 2)
    reply = _message("toolResult", [{"type": "text", "text": "second"}], 2)
    for result in (old, reply):
        result["message"]["toolCallId"] = "x"
    if missing == "call":
        request.pop("timestamp")
    elif missing == "reply":
        reply.pop("timestamp")
    events, _ = _convert(
        tmp_path, [_message("assistant", [call], 0), old, request, reply]
    )
    assert [e["response_body"] for e in events if e["type"] == "tool_dispatch"] == [
        "first",
        "second",
    ]


def test_late_reply_does_not_block_same_tool_reuse(tmp_path: Path) -> None:
    call = {"type": "toolCall", "id": "x", "name": "lookup", "arguments": {}}
    first = _message("toolResult", [{"type": "text", "text": "one"}], 1)
    second = _message("toolResult", [{"type": "text", "text": "two"}], 3)
    for reply in (first, second):
        reply["message"].update(toolCallId="x", toolName="lookup")
    rows = [
        _message("assistant", [call], 0),
        first,
        first,
        _message("assistant", [call], 2),
        second,
    ]
    events, _ = _convert(tmp_path, rows)
    assert [e["response_body"] for e in events if e["type"] == "tool_dispatch"] == [
        "one",
        "two",
    ]


def test_sequential_id_reuse_still_matches_unnamed_replies(tmp_path: Path) -> None:
    rows = []
    for i, name in enumerate(["list", "lookup"]):
        call = {"type": "toolCall", "id": "x", "name": name, "arguments": {}}
        result = _message("toolResult", [{"type": "text", "text": name}], 2 * i + 1)
        result["message"]["toolCallId"] = "x"
        rows.extend([_message("assistant", [call], 2 * i), result])
    events, _ = _convert(tmp_path, rows)
    assert [
        (e["tool_name"], e["response_body"])
        for e in events
        if e["type"] == "tool_dispatch"
    ] == [("list", "list"), ("lookup", "lookup")]


def _background_call(rows, session_id, outcome=None, *, action="poll", text="waiting"):
    key = str(len(rows))
    if outcome is None:
        tool = "exec"
        args = {"command": f"mcporter call lookup query:{session_id}"}
        details = {"status": "running", "sessionId": session_id}
    else:
        tool = "process"
        args = {"action": action, "sessionId": session_id}
        details = {"sessionId": session_id, **outcome}

    call = {"type": "toolCall", "name": tool, "id": key, "arguments": args}
    rows.append(_message("assistant", [call], len(rows)))
    reply = _message("toolResult", [{"type": "text", "text": text}], len(rows))
    reply["message"].update(toolCallId=key, toolName=tool, details=details)
    rows.append(reply)


@pytest.mark.parametrize(
    "outcome",
    [
        None,
        {"status": "running"},
        {"status": "failed", "exitCode": 1},
        {"status": "completed", "exitCode": 2},
        {"status": "completed", "exitCode": False},
        {"status": "completed", "exitSignal": "SIGTERM"},
        {"status": "completed", "exitCode": 0, "sessionId": "other"},
    ],
)
def test_background_lookup_needs_confirmed_success(tmp_path, outcome):
    rows = []
    _background_call(rows, "one")
    if outcome:
        _background_call(rows, "one", outcome)
    events, _ = _convert(tmp_path, rows)
    calls = [e for e in events if e["type"] == "tool_dispatch"]
    assert calls[0]["tool_name"] == "exec"
    assert calls[0]["response_status"] == 200
    assert calls[1]["tool_name"] == "lookup"
    assert calls[1]["response_status"] == 500


@pytest.mark.parametrize("drained", [False, True])
@pytest.mark.parametrize(
    "output, status",
    [
        ('{"status_code":404,"content":"not found"}', 200),
        ('{"status_code":200,"content":"article"}', 200),
        ('{"detail":[{"type":"missing","loc":["body"],"msg":"required"}]}', 422),
        ("Error: no reply", 500),
    ],
)
def test_background_result_uses_process_output(
    tmp_path: Path, drained: bool, output: str, status: int
) -> None:
    rows = []
    _background_call(rows, "one")
    if drained:
        _background_call(rows, "one", {"status": "running"}, text=output)
    terminal = "(no new output)" if drained else output
    display = terminal + "\n\nProcess exited with code 0."
    done = {"status": "completed", "exitCode": 0, "aggregated": output}
    _background_call(rows, "one", done, text=display)

    events, _ = _convert(tmp_path, rows)
    calls = [e for e in events if e["type"] == "tool_dispatch"]
    assert calls[0]["response_body"] == "waiting"
    assert calls[-1]["response_body"] == display
    assert calls[1]["tool_name"] == "lookup"
    assert calls[1]["response_body"] == output
    assert calls[1]["response_status"] == status


@pytest.mark.parametrize("aggregated", [None, "", "   ", 42, {"unexpected": True}])
def test_background_result_without_output_keeps_poll_text(
    tmp_path: Path, aggregated: Any
) -> None:
    rows = []
    _background_call(rows, "one")
    done = {"status": "completed", "exitCode": 0, "aggregated": aggregated}
    _background_call(rows, "one", done, text="found")
    events, _ = _convert(tmp_path, rows)
    calls = [e for e in events if e["type"] == "tool_dispatch"]
    assert calls[1]["response_body"] == "found"


def test_background_output_cannot_clear_a_poll_error(tmp_path: Path) -> None:
    rows = []
    _background_call(rows, "one")
    done = {"status": "completed", "exitCode": 0, "aggregated": "partial"}
    _background_call(rows, "one", done, text="Error: no reply")
    events, _ = _convert(tmp_path, rows)
    calls = [e for e in events if e["type"] == "tool_dispatch"]
    assert calls[1]["response_status"] == 500


def test_reordered_launch_keeps_the_first_terminal_poll(tmp_path: Path) -> None:
    rows = []
    _background_call(rows, "one")
    done = {"status": "completed", "exitCode": 0}
    _background_call(rows, "one", done, text="found")
    _background_call(rows, "one", done, text="later")
    # Store the actual completion before its launch, without changing time.
    events, _ = _convert(tmp_path, rows[2:4] + rows[:2] + rows[4:])
    calls = [e for e in events if e["type"] == "tool_dispatch"]
    assert [e["response_body"] for e in calls] == [
        "waiting",
        "found",
        "found",
        "later",
    ]
    assert calls[1]["tool_name"] == "lookup"
    assert calls[1]["response_status"] == 200


def test_older_poll_cannot_complete_a_reused_session(tmp_path: Path) -> None:
    rows = []
    _background_call(rows, "one")
    done = {"status": "completed", "exitCode": 0}
    _background_call(rows, "one", done, text="first")
    _background_call(rows, "one")
    events, _ = _convert(tmp_path, rows[:2] + rows[4:] + rows[2:4])
    assert [
        (e["response_status"], e["response_body"])
        for e in events
        if e["type"] == "tool_dispatch" and e["tool_name"] == "lookup"
    ] == [(200, "first"), (500, "waiting")]


@pytest.mark.parametrize("gap", [True, False])
def test_poll_order_follows_file_for_undated_or_tied_turns(
    tmp_path: Path, gap: bool
) -> None:
    rows = []
    _background_call(rows, "one")
    done = {"status": "completed", "exitCode": 0}
    _background_call(rows, "one", done, text="found")
    rows = rows[2:] + rows[:2]
    if gap:
        prompt = _message("user", [{"type": "text", "text": "find it"}], 0)
        prompt.pop("timestamp")
        rows.insert(0, prompt)
    else:
        rows[0]["timestamp"] = rows[2]["timestamp"]
    events, _ = _convert(tmp_path, rows)
    lookup = next(e for e in events if e.get("tool_name") == "lookup")
    assert lookup["response_status"] == 500


def test_background_polls_resolve_only_their_own_lookup(tmp_path):
    rows = []
    done = {"status": "completed", "exitCode": 0}
    _background_call(rows, "one")
    _background_call(rows, "two")
    _background_call(rows, "two", {"status": "running"})
    _background_call(rows, "two", done, text="found")
    _background_call(rows, "one", done, action="kill")
    events, _ = _convert(tmp_path, rows)
    calls = [e for e in events if e["type"] == "tool_dispatch"]
    assert [e["response_body"] for e in calls if e["tool_name"] == "exec"] == [
        "waiting",
        "waiting",
    ]
    assert [
        (e["request_body"]["query"], e["response_status"], e["response_body"])
        for e in calls
        if e["tool_name"] == "lookup"
    ] == [("one", 500, "waiting"), ("two", 200, "found")]


def test_background_lookup_after_setup_uses_its_terminal_poll(tmp_path):
    rows = []
    _background_call(rows, "one")
    args = rows[0]["message"]["content"][0]["arguments"]
    args["command"] = "set -e\n" + args["command"]
    done = {"status": "completed", "exitCode": 0, "aggregated": "Error: missing"}
    _background_call(rows, "one", done, text="done")

    events, _ = _convert(tmp_path, rows)
    launch, lookup, poll = [e for e in events if e["type"] == "tool_dispatch"]
    assert launch["response_body"] == "waiting"
    assert poll["response_body"] == "done"
    assert launch["mcporter_transport_for"] == lookup["tool_use_id"]
    assert poll["mcporter_transport_for"] == lookup["tool_use_id"]
    assert lookup["response_body"] == "Error: missing"
    assert lookup["response_status"] == 500


@pytest.mark.parametrize("early", [False, True])
def test_completed_background_lookup_keeps_tool_diagnostic(tmp_path, early):
    rows = []
    _background_call(rows, "one")
    error = "Error: no reply"
    if early:
        _background_call(rows, "one", {"status": "running"}, text=error)
    done = {"status": "completed", "exitCode": 0}
    _background_call(rows, "one", done, text="finished" if early else error)
    events, _ = _convert(tmp_path, rows)
    calls = [e for e in events if e["type"] == "tool_dispatch"]
    assert calls[1]["response_status"] == 500
    assert calls[-1]["response_status"] == 200


def _message(role: str, content: list[dict[str, Any]], second: int) -> dict[str, Any]:
    return {
        "type": "message",
        "timestamp": f"2026-01-01T10:00:0{second}Z",
        "message": {"role": role, "content": content},
    }


def _convert(
    tmp_path: Path, events: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    session = tmp_path / "session.jsonl"
    session.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    output = tmp_path / "trace.jsonl"
    task = {"task_id": "T001", "tools": [{"name": "lookup"}]}
    metadata = convert_session_to_trace(
        str(session), task, str(output), preloaded_audit_data={}
    )
    return [
        json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()
    ], metadata


@pytest.mark.parametrize("early", [False, True])
@pytest.mark.parametrize(
    ("aggregate", "exit_code", "expected"),
    [(None, 0, 422), (" ", 0, 422), ('{"ok":true}', 0, 200), (None, 1, 500)],
)
def test_legacy_poll_validation_status(
    tmp_path: Path, early: bool, aggregate: str | None, exit_code: int, expected: int
) -> None:
    rows = []
    error = '{"detail":[{"type":"missing","loc":["body"],"msg":"required"}]}'
    _background_call(rows, "one")
    if early:
        _background_call(
            rows, "one", {"status": "running"}, text=error + "\n\nProcess still running."
        )
    terminal = "(no new output)" if early else error
    display = terminal + f"\n\nProcess exited with code {exit_code}."
    done = {"status": "failed" if exit_code else "completed", "exitCode": exit_code}
    if aggregate is not None:
        done["aggregated"] = aggregate
    _background_call(rows, "one", done, text=display)

    events, _ = _convert(tmp_path, rows)
    calls = [e for e in events if e["type"] == "tool_dispatch"]
    assert calls[-1]["response_body"] == display
    assert calls[1]["response_body"] == (aggregate if aggregate and aggregate.strip() else display)
    assert calls[1]["response_status"] == expected


def test_legacy_poll_validation_needs_matching_session_and_body(tmp_path: Path) -> None:
    rows = []
    error = '{"detail":[{"type":"missing","loc":["body"],"msg":"required"}]}'
    _background_call(rows, "one")
    _background_call(rows, "two")
    _background_call(
        rows, "one", {"status": "running"}, text=error + "\n\nProcess still running."
    )
    done = {"status": "completed", "exitCode": 0}
    _background_call(rows, "two", done, text=error + "\nextra\n\nProcess exited with code 0.")
    _background_call(rows, "one", done, text="(no new output)\n\nProcess exited with code 0.")
    events, _ = _convert(tmp_path, rows)
    lookups = [e for e in events if e.get("tool_name") == "lookup"]
    assert [e["response_status"] for e in lookups] == [422, 200]


@pytest.mark.parametrize("early", [False, True])
def test_legacy_poll_recovers_one_complete_receipt(tmp_path: Path, early: bool) -> None:
    rows = []
    receipt = '{"error":"Note mem_missing not found"}'
    _background_call(rows, "one")
    _background_call(rows, "other")
    if early:
        _background_call(
            rows,
            "one",
            {"status": "running"},
            text=receipt + "\n\nProcess still running.",
        )
    done = {"status": "completed", "exitCode": 0}
    empty = "(no new output)"
    notice = "\n\nProcess exited with code 0."
    display = (empty if early else receipt) + notice
    _background_call(rows, "one", done, text=display)
    _background_call(rows, "other", done, text=empty + notice)

    events, _ = _convert(tmp_path, rows)
    lookups = [e for e in events if e.get("tool_name") == "lookup"]
    assert [e["response_body"] for e in lookups] == [receipt, empty + notice]
    assert lookups[0]["response_status"] == 200
    polls = [e for e in events if e.get("tool_name") == "process"]
    assert polls[-2]["response_body"] == display
    if early:
        assert polls[0]["response_body"] == receipt + "\n\nProcess still running."


@pytest.mark.parametrize(
    "first, last",
    [
        ('{"ok":true}', '{"ok":false}'),
        ('{"ok":true}', "extra"),
        ("extra", '{"ok":true}'),
        ('{"ok":true} more', "(no new output)"),
        ('{"ok":', "true}"),
    ],
)
def test_legacy_poll_keeps_ambiguous_display(
    tmp_path: Path, first: str, last: str
) -> None:
    rows = []
    _background_call(rows, "one")
    _background_call(
        rows, "one", {"status": "running"}, text=first + "\n\nProcess still running."
    )
    display = last + "\n\nProcess exited with code 0."
    done = {"status": "completed", "exitCode": 0}
    _background_call(rows, "one", done, text=display)
    events, _ = _convert(tmp_path, rows)
    lookup = next(e for e in events if e.get("tool_name") == "lookup")
    assert lookup["response_body"] == display


@pytest.mark.parametrize("exit_code", [0, 1])
def test_legacy_receipt_cannot_override_terminal_evidence(
    tmp_path: Path, exit_code: int
) -> None:
    rows = []
    _background_call(rows, "one")
    _background_call(
        rows, "one", {"status": "running"}, text='{"ok":true}\n\nProcess still running.'
    )
    display = f"(no new output)\n\nProcess exited with code {exit_code}."
    done = {"status": "completed", "exitCode": exit_code}
    if exit_code == 0:
        done["aggregated"] = '{"ok":false}'
    _background_call(rows, "one", done, text=display)
    events, _ = _convert(tmp_path, rows)
    lookup = next(e for e in events if e.get("tool_name") == "lookup")
    assert lookup["response_body"] == done.get("aggregated", display)
    assert lookup["response_status"] == (500 if exit_code else 200)
