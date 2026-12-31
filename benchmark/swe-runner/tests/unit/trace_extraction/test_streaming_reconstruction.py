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

"""Characterize whole-session output while bounding ignored-record memory."""

from __future__ import annotations

import hashlib
import json
import tracemalloc
from pathlib import Path

import pytest

from swe_runner.trace_extraction.helpers import ExtractionError
from swe_runner.trace_extraction.openclaw_jsonl import iter_openclaw_jsonl_traces, reconstruct_openclaw_jsonl_session


def events(header_position: str = "late") -> list[dict]:
    rows = [
        {"type": "message", "timestamp_ns": 10, "message": {"role": "user", "content": "Fix issue: owner__repo-17"}},
        {
            "type": "message",
            "id": "first",
            "timestamp_ns": 20,
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "answer"},
                    {"type": "toolCall", "id": "call", "name": "read", "arguments": {"path": "fixture"}},
                ],
                "model": "fixture-model",
                "provider": "fixture-provider",
                "usage": {
                    "input": 12,
                    "output": 3,
                    "cacheRead": 2,
                    "cacheWrite": 1,
                    "reasoningTokens": 1,
                    "totalTokens": 16,
                    "cost": 0.25,
                },
            },
        },
        {
            "type": "message",
            "timestamp_ns": 30,
            "message": {
                "role": "toolResult",
                "toolCallId": "call",
                "toolName": "read",
                "isError": False,
                "content": [],
            },
        },
        {
            "type": "message",
            "id": "second",
            "timestamp_ns": 40,
            "message": {"role": "assistant", "content": "done", "usage": {"input": 4, "output": 1}},
        },
    ]
    header = {"type": "session", "id": "session-fixture"}
    if header_position == "first":
        rows.insert(0, header)
    elif header_position == "late":
        rows.extend([{"type": "session", "id": ""}, header, {"type": "session", "id": "ignored-second-id"}])
    return rows


def write_events(path: Path, rows: list[dict], ending: str = "\n") -> None:
    path.write_bytes((ending.join(json.dumps(row, ensure_ascii=False) for row in rows) + ending).encode("utf-8"))


@pytest.mark.parametrize("blank_role", ["", " \t"])
@pytest.mark.parametrize("index", [1, 2, 3, 4])
def test_blank_envelope_role_preserves_nested_message(tmp_path: Path, blank_role: str, index: int) -> None:
    path = tmp_path / "session.jsonl"
    rows = events("first")
    write_events(path, rows)
    expected = reconstruct_openclaw_jsonl_session(path)
    assert expected is not None
    rows[index]["role"] = blank_role
    write_events(path, rows)
    assert reconstruct_openclaw_jsonl_session(path) == expected


@pytest.mark.parametrize("outer, nested", [("user", "assistant"), (" ", None)])
def test_non_assistant_envelope_does_not_add_usage(tmp_path: Path, outer: str, nested: str | None) -> None:
    path = tmp_path / "session.jsonl"
    write_events(path, [{"role": outer, "message": {"role": nested, "usage": {"input": 31, "output": 12}}}])
    assert reconstruct_openclaw_jsonl_session(path) is None


def test_flat_content_blocks_preserve_the_selected_trace(tmp_path: Path) -> None:
    path = tmp_path / "agents/main/sessions/trial.jsonl"
    path.parent.mkdir(parents=True)
    rows = events("first")
    rows[1]["message"]["content"] = [{"type": "text", "text": "Issue ID: owner__repo-17"}]
    rows[3]["message"]["content"] = [{"type": "text", "text": "file contents"}]
    write_events(path, rows)
    expected = reconstruct_openclaw_jsonl_session(path)
    assert expected is not None and expected["issue_id"] == "owner__repo-17"
    assert expected["file_read_tool_count"] == 1
    assert expected["steps"][1]["tool_responses"][0]["response"] == "file contents"

    for row in rows:
        if "message" in row:
            row.update(row.pop("message"))
    write_events(path, rows)
    selected = iter_openclaw_jsonl_traces(
        profile_dirs=[tmp_path], instance_ids={"owner__repo-17"}, start_ns=0, end_ns=50
    )
    assert selected == [expected]


@pytest.mark.parametrize("empty_content", [[], [None, "ignored"]])
def test_flat_content_preserves_other_message_sources(tmp_path: Path, empty_content: list) -> None:
    path = tmp_path / "session.jsonl"
    rows = events("first")
    rows[1] = {"role": "user", "content": empty_content, "text": "Issue ID: owner__repo-17"}
    rows[2]["content"] = [{"type": "toolCall", "name": "edit"}]
    rows[4]["parts"] = [{"type": "text", "text": "explicit parts"}]
    rows[4]["content"] = [{"type": "text", "text": "duplicate"}]
    write_events(path, rows)
    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None and trace["issue_id"] == "owner__repo-17"
    assert trace["tool_call_counts"] == {"read": 1}
    assert trace["steps"][1]["assistant_output"] == [{"type": "text", "content": "explicit parts"}]


@pytest.mark.parametrize("empty", [[], [None, "ignored"]])
@pytest.mark.parametrize("layout", ["nested-content", "nested-parts", "flat-parts", "envelope-parts"])
def test_empty_blocks_do_not_hide_selected_session(tmp_path: Path, empty: list, layout: str) -> None:
    path = tmp_path / "agents/general/sessions/case.jsonl"
    path.parent.mkdir(parents=True)
    prompt = "Issue ID: owner__repo-17"
    user = {"role": "user", "content": prompt}
    call = {"type": "toolCall", "name": "read", "arguments": {"path": "a"}}
    assistant = {"role": "assistant", "content": [call], "usage": {"input": 31}}
    if layout == "nested-content":
        rows = [{"message": {"role": "user", "content": empty, "text": prompt}}, {"message": assistant}]
    elif layout == "nested-parts":
        rows = [{"message": {"parts": empty, **item}} for item in (user, assistant)]
    elif layout == "flat-parts":
        rows = [{"parts": empty, **item} for item in (user, assistant)]
    else:
        rows = [{"parts": empty, "message": {"parts": empty, **item}} for item in (user, assistant)]
    write_events(path, rows)
    selected = iter_openclaw_jsonl_traces(
        profile_dirs=[tmp_path], instance_ids={"owner__repo-17"}, start_ns=0, end_ns=50
    )
    assert len(selected) == 1
    assert selected[0]["initial_user_message"] == prompt
    assert selected[0]["tool_call_counts"] == {"read": 1}
    assert selected[0]["total_input_tokens"] == 31


@pytest.mark.parametrize("summary_only", [False, True])
@pytest.mark.parametrize("blank", [" \t\n", [{"type": "text", "text": ""}], [{"type": "text", "text": "　"}]])
def test_blank_content_does_not_hide_text_in_the_same_prompt(
    tmp_path: Path, blank: str | list, summary_only: bool
) -> None:
    path = tmp_path / "agents/general/sessions/case.jsonl"
    path.parent.mkdir(parents=True)
    rows = events("first")
    prompt = "  Issue ID: owner__repo-17\n"
    rows[1]["message"].update(content=blank, text=prompt)
    write_events(path, rows)

    selected = iter_openclaw_jsonl_traces(
        profile_dirs=[tmp_path],
        instance_ids={"general", "owner__repo-17"},
        start_ns=0,
        end_ns=50,
        summary_only=summary_only,
    )
    (trace,) = selected
    assert trace["issue_id"] == "owner__repo-17"
    assert trace["initial_user_message"] == prompt
    assert trace["total_input_tokens"] == 16


def test_first_usable_parts_keep_precedence_over_text(tmp_path: Path) -> None:
    path = tmp_path / "case.jsonl"
    rows = events("first")
    rows[1]["parts"] = [{"type": "text", "text": "First prompt"}]
    rows[1]["message"]["text"] = "Issue ID: unrelated__repo-33"
    rows[4]["message"].update(content="  ", text="alternate answer")
    write_events(path, rows)

    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace["initial_user_message"] == "First prompt"
    assert trace["issue_id"] is None
    assert trace["steps"][1]["assistant_output"] == [{"type": "text", "content": "  "}]


@pytest.mark.parametrize("blank", [" \t\n", [{"type": "text", "text": "　"}]])
def test_blank_user_turn_does_not_hide_selected_session(tmp_path: Path, blank: str | list) -> None:
    path = tmp_path / "agents/general/sessions/case.jsonl"
    path.parent.mkdir(parents=True)
    rows = events("first")
    prompt = "  Issue ID: owner__repo-17\n"
    rows[1]["message"]["content"] = prompt
    rows.insert(1, {"role": "user", "content": blank})
    write_events(path, rows)

    selected = iter_openclaw_jsonl_traces(
        profile_dirs=[tmp_path], instance_ids={"owner__repo-17"}, start_ns=0, end_ns=50
    )
    assert len(selected) == 1
    assert selected[0]["initial_user_message"] == prompt
    assert selected[0]["issue_id"] == "owner__repo-17"
    assert selected[0]["total_input_tokens"] == 16


def test_followup_issue_id_does_not_replace_first_prompt(tmp_path: Path) -> None:
    path = tmp_path / "case.jsonl"
    rows = events("first")
    rows.insert(2, {"role": "user", "content": "Issue ID: unrelated__repo-33"})
    write_events(path, rows)
    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace["initial_user_message"] == "Fix issue: owner__repo-17"
    assert trace["issue_id"] is None


@pytest.mark.parametrize("position", ["first", "late", "absent"])
@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"])
def test_canonical_trace_matches_baseline_golden(tmp_path, position, ending):
    path = tmp_path / "fallback-session.jsonl"
    write_events(path, events(position), ending)
    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    trace["session_file"] = "<fixture>"
    canonical = json.dumps(trace, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    expected = {
        "first": "0113f86fd1ab999fffb11218c37ff86d2ce191abbac758a2ae6f8bf5108be8ea",
        "late": "0113f86fd1ab999fffb11218c37ff86d2ce191abbac758a2ae6f8bf5108be8ea",
        "absent": "bf9a02f3348361aee819826f63019356cffe4c5c8f73c61b99897470e4aee2ab",
    }
    assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == expected[position]


def test_non_model_usage_does_not_consume_tool_responses(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    rows = events("absent")
    rows[0]["message"]["usage"] = {"input": 80}
    rows[2]["message"]["usage"] = {"input": 80}
    write_events(path, rows)

    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["llm_turn_count"] == 2
    assert trace["total_input_tokens"] == 16
    assert trace["tool_result_count"] == 1
    assert trace["steps"][1]["tool_response_count"] == 1


@pytest.mark.parametrize("role", [None, False, 0, [], {}])
@pytest.mark.parametrize("nested", [False, True])
def test_malformed_role_does_not_consume_pending_response(tmp_path: Path, role: object, nested: bool) -> None:
    path = tmp_path / "session.jsonl"
    rows = events("absent")
    bad = {"role": role, "usage": {"input": 80}}
    rows.insert(-1, {"message": bad} if nested else bad)
    rows[-1]["role"] = role  # The usable nested assistant role still wins.
    write_events(path, rows)

    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["total_input_tokens"] == 16
    assert trace["llm_turn_count"] == 2
    assert trace["steps"][1]["tool_response_count"] == 1


def test_flat_non_model_usage_and_legacy_roleless_usage(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    rows = [{"role": role, "usage": {"input": 80}} for role in ("user", "toolResult", "system")]
    write_events(path, rows)
    assert reconstruct_openclaw_jsonl_session(path) is None

    write_events(path, [*rows, {"usage": {"input": 10}}])
    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["llm_turn_count"] == 1
    assert trace["total_input_tokens"] == 10


def test_reconstruction_does_not_bulk_read_transcript(tmp_path, monkeypatch):
    path = tmp_path / "fixture.jsonl"
    write_events(path, events())
    original = Path.read_text

    def bounded_read(candidate, *args, **kwargs):
        if candidate == path:
            raise AssertionError("Reconstruction must not allocate the whole raw transcript")
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", bounded_read)
    result = reconstruct_openclaw_jsonl_session(path)
    assert result is not None and result["total_steps"] == 2


def test_ignored_record_memory_is_bounded_by_one_record(tmp_path):
    path = tmp_path / "fixture.jsonl"
    write_events(path, events())
    expected = reconstruct_openclaw_jsonl_session(path)
    assert expected is not None
    ignored = json.dumps({"type": "progress", "unused": "x" * 32768}) + "\n"
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(ignored * 128)
        handle.writelines(json.dumps(row) + "\n" for row in events())
    tracemalloc.start()
    try:
        actual = reconstruct_openclaw_jsonl_session(path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert actual == expected
    assert peak < 2_000_000, f"Ignored 4 MiB transcript retained {peak} bytes"


def test_malformed_lines_keep_legacy_line_numbers(tmp_path, caplog):
    path = tmp_path / "fixture.jsonl"
    # splitlines has historically treated U+2028 as a line boundary as well.
    path.write_text(
        "\n[]\n{broken\u2028{broken\n" + "\n".join(json.dumps(row) for row in events()) + "\n", encoding="utf-8"
    )
    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None and trace["total_steps"] == 2
    assert "line=3" in caplog.text
    assert "line=4" in caplog.text


def test_no_usage_records_still_produce_no_trace(tmp_path):
    path = tmp_path / "empty.jsonl"
    for content in ("", "\n[]\nnull\n", json.dumps({"type": "session", "id": "session"})):
        path.write_text(content, encoding="utf-8")
        assert reconstruct_openclaw_jsonl_session(path) is None


def test_source_handle_closes_on_processing_error(tmp_path, monkeypatch):
    path = tmp_path / "fixture.jsonl"
    write_events(path, [{"type": "message", "usage": {"input": 1}}])
    handle = path.open("r", encoding="utf-8")
    original = Path.open

    def tracked_open(candidate, *args, **kwargs):
        return handle if candidate == path else original(candidate, *args, **kwargs)

    def fail_processing(entry):
        assert not handle.closed
        raise ExtractionError("injected entry processing error")

    monkeypatch.setattr(Path, "open", tracked_open)
    monkeypatch.setattr("swe_runner.trace_extraction.openclaw_jsonl._entry_parts", fail_processing)
    with pytest.raises(ExtractionError, match="injected entry processing error"):
        reconstruct_openclaw_jsonl_session(path)
    assert handle.closed


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"])
@pytest.mark.parametrize("legacy_boundary", [False, True])
def test_unicode_content_survives_full_transcript_reconstruction(tmp_path, separator, legacy_boundary):
    rows = events("first")
    rows[2]["message"]["content"][0]["text"] = f"before{separator}after"
    rows[2]["message"]["content"][1]["arguments"]["path"] = f"part{separator}two"
    rows[3]["message"]["content"] = [{"type": "text", "text": f"tool{separator}result"}]
    path = tmp_path / "transcript.jsonl"
    # JSON encoders may emit the very same string with or without escaping it.
    serialized = [json.dumps(event, ensure_ascii=True) for event in rows]
    path.write_text("\n".join(serialized) + "\n", encoding="utf-8")
    expected = reconstruct_openclaw_jsonl_session(path)
    assert expected is not None and expected["total_steps"] == 2
    records = [json.dumps(event, ensure_ascii=False) for event in rows]
    if legacy_boundary:
        records[1:3] = ["\u2028".join(records[1:3])]
    path.write_text("\r\n".join(records) + "\r\n", encoding="utf-8")
    assert reconstruct_openclaw_jsonl_session(path) == expected


@pytest.mark.parametrize("include_steps", [True, False])
@pytest.mark.parametrize("nested", [True, False])
def test_unmetered_tool_calls_contribute_to_session_metrics(tmp_path: Path, include_steps: bool, nested: bool) -> None:
    path = tmp_path / "calls.jsonl"
    call = {
        "role": "assistant",
        "content": [
            {"type": "toolCall", "name": "read", "id": "r"},
            {"type": "toolCall", "name": "exec", "id": "t", "arguments": {"command": "pytest -q"}},
        ],
    }
    rows = [
        {"type": "custom", "message": call},
        {**call, "role": "user"},
        {"message": call} if nested else call,
        {"role": "toolResult", "toolName": "read", "toolCallId": "r"},
        {"role": "toolResult", "toolName": "exec", "toolCallId": "t"},
    ]
    write_events(path, rows)
    assert reconstruct_openclaw_jsonl_session(path, include_steps=include_steps) is None

    rows.append({"role": "assistant", "usage": {"input": 10, "output": 3}})
    write_events(path, rows)
    trace = reconstruct_openclaw_jsonl_session(path, include_steps=include_steps)
    assert trace is not None
    assert trace["tool_call_count"] == trace["tool_result_count"] == 2
    assert trace["tool_call_counts"] == {"read": 1, "exec": 1}
    assert trace["file_read_tool_count"] == trace["exec_command_count"] == trace["pytest_command_count"] == 1
    assert trace["llm_turn_count"] == trace["total_steps"] == 1
    assert (trace["total_input_tokens"], trace["total_output_tokens"]) == (10, 3)
    if include_steps:
        assert trace["steps"][0]["tool_call_count"] == 0
        assert trace["steps"][0]["tool_response_count"] == 2
