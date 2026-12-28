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

"""Follow the final OpenClaw conversation when a tool result was rewritten."""

import csv
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.trace_extraction.helpers import ExtractionError
from swe_runner.trace_extraction.openclaw_jsonl import reconstruct_openclaw_jsonl_session


def _message(key, parent, role, content, **fields):
    return {"type": "message", "id": key, "parentId": parent, "message": {"role": role, "content": content, **fields}}


def _call(key, parent, call):
    return _message(
        key,
        parent,
        "assistant",
        [{"type": "toolCall", "name": "read", "id": call, "arguments": {"path": "notes"}}],
        usage={"input": 10, "output": 2, "cacheRead": 4, "cost": 0.125},
        model="local",
    )


def _history():
    return [
        {"type": "session", "id": "demo", "version": 3},
        _message("u", None, "user", "Issue ID: org__example-1"),
        _call("a", "u", "A"),
        _message("old", "a", "toolResult", "long response", toolCallId="A", toolName="read"),
        _call("discarded", "old", "B"),
        _message("new", "a", "toolResult", "short", toolCallId="A", toolName="read"),
        _call("b", "new", "B"),
        _message("result", "b", "toolResult", "ok", toolCallId="B", toolName="read"),
        _message("end", "result", "assistant", "done", usage={"input": 10, "output": 2}),
    ]


def _write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


@pytest.mark.parametrize("explicit", [True, False])
def test_analysis_counts_rewritten_suffix_once(tmp_path: Path, explicit: bool):
    profiles = tmp_path / "profiles"
    path = profiles / "case/agents/main/sessions/demo.jsonl"
    _write(path, _history())
    original = path.read_bytes()
    output = tmp_path / "out"
    args = ["analyze-traces", "--openclaw-profiles-dir", str(profiles), "--output", str(output)]
    if explicit:
        metadata = tmp_path / "run_metadata.json"
        metadata.write_text(
            json.dumps({"session_ids": {"org__example-1": "demo"}, "started_at_ns": 1, "ended_at_ns": 100}),
            encoding="utf-8",
        )
        args.extend(["--run-metadata", str(metadata)])
    else:
        args.extend(["--start", "2026-01-01T00:00:00Z"])
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    report = output / "analyze-traces"
    (trace,) = list((report / "traces").glob("*/*.json"))
    data = json.loads(trace.read_text(encoding="utf-8"))
    assert [s["event_id"] for s in data["steps"]] == ["a", "b", "end"]
    assert (data["total_steps"], data["total_input_tokens"], data["total_output_tokens"]) == (3, 30, 6)
    assert data["total_cache_read_tokens"] == 8
    assert data["tool_call_counts"] == data["tool_result_counts"] == {"read": 2}
    assert [s["tool_responses"][0]["response"] for s in data["steps"][1:]] == ["short", "ok"]
    with (report / "trace_metrics/trace_metrics.csv").open(encoding="utf-8-sig", newline="") as f:
        (row,) = list(csv.reader(f))[1:]
    assert row[0:7] == ["org__example-1", "demo", "local", "30", "6", "3", "3"]
    assert path.read_bytes() == original


def test_append_during_reconstruction_cannot_publish_a_stale_path(tmp_path, monkeypatch):
    from swe_runner.trace_extraction import openclaw_jsonl

    path = tmp_path / "growing.jsonl"
    _write(path, _history())
    original = openclaw_jsonl._entry_parts

    def append_during_read(entry):
        if entry.get("id") == "b":
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(_message("later", "old", "assistant", "retry", usage={"input": 1})) + "\n")
        return original(entry)

    monkeypatch.setattr(openclaw_jsonl, "_entry_parts", append_during_read)
    with pytest.raises(ExtractionError, match="growing.jsonl"):
        reconstruct_openclaw_jsonl_session(path)


def test_branch_metadata_selects_the_leaf_even_without_usage(tmp_path):
    rows = _history()
    rows.append({"type": "custom", "id": "tip", "parentId": "old", "data": {}})
    _write(tmp_path / "s.jsonl", rows)
    data = reconstruct_openclaw_jsonl_session(tmp_path / "s.jsonl")
    assert data["total_steps"] == 1
    assert data["steps"][0]["tool_responses"][0]["response"] == "long response"


def test_quoted_call_selects_the_branch_without_consuming_its_result(tmp_path: Path) -> None:
    rows = _history()
    rows.append({**_call("tip", "old", "A"), "type": "custom"})
    path = tmp_path / "session.jsonl"
    _write(path, rows)

    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["total_input_tokens"] == 10
    assert trace["total_cost"] == 0.125
    assert trace["tool_call_counts"] == {"read": 1}
    (step,) = trace["steps"]
    assert step["event_id"] == "a"
    assert step["tool_responses"][0]["response"] == "long response"


def test_flat_metadata_cannot_select_another_case_or_add_usage(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    _write(
        path,
        [
            {"type": "session", "id": "demo", "timestamp_ns": 7, "usage": {"input": 90}},
            {"type": "custom", "message": {"role": "user", "content": "Issue ID: org__old-3"}},
            {"type": "message", "message": {"role": "user", "content": "Issue ID: org__new-4"}},
            {"usage": {"input": 10}},
        ],
    )
    trace = reconstruct_openclaw_jsonl_session(path, instance_ids={"org__new-4"}, window=(1, 10))
    assert trace is not None
    assert trace["session_id"] == "demo"
    assert trace["total_input_tokens"] == 10
    assert trace["total_steps"] == 1


def test_unlinked_log_keeps_physical_order_and_repeated_calls(tmp_path):
    rows = _history()
    for row in rows:
        row.pop("parentId", None)
    _write(tmp_path / "s.jsonl", rows)
    data = reconstruct_openclaw_jsonl_session(tmp_path / "s.jsonl")
    assert data["total_steps"] == 4
    assert data["tool_call_count"] == 3


def test_same_call_id_on_one_branch_counts_twice(tmp_path):
    rows = _history()
    rows[5]["parentId"] = "discarded"
    _write(tmp_path / "s.jsonl", rows)
    data = reconstruct_openclaw_jsonl_session(tmp_path / "s.jsonl")
    assert data["total_steps"] == 4
    assert data["tool_call_count"] == 3


def test_replacement_root_does_not_keep_old_model_or_timestamps(tmp_path):
    rows = _history()
    rows[2].update(timestamp_ns=50)
    rows.extend(
        [
            _message("restart", None, "user", "Issue ID: other"),
            _message("final", "restart", "assistant", "ok", model="next", usage={"input": 5}),
        ]
    )
    _write(tmp_path / "s.jsonl", rows)
    data = reconstruct_openclaw_jsonl_session(tmp_path / "s.jsonl")
    assert data["issue_id"] == "other"
    assert data["models"] == ["next"]
    assert data["total_input_tokens"] == 5
    assert data["tool_call_count"] == 0


@pytest.mark.parametrize(
    "edit", [{"id": "a"}, {"parentId": "missing"}, {"parentId": "end"}, {"id": None}, {"parentId": []}]
)
def test_ambiguous_transcript_does_not_publish_a_total(tmp_path, edit):
    rows = _history()
    rows[-1].update(edit)
    path = tmp_path / "ambiguous.jsonl"
    _write(path, rows)
    with pytest.raises(ExtractionError, match="ambiguous.jsonl"):
        reconstruct_openclaw_jsonl_session(path)


@pytest.mark.parametrize("pos", [1, 4])
def test_mixed_links_do_not_silently_select_an_unrelated_history(tmp_path, pos):
    rows = _history()
    del rows[pos]["parentId"]
    path = tmp_path / "mixed.jsonl"
    _write(path, rows)
    with pytest.raises(ExtractionError, match="mixed.jsonl"):
        reconstruct_openclaw_jsonl_session(path)


@pytest.mark.parametrize("linked", [True, False])
def test_trailing_header_after_active_history(tmp_path: Path, linked: bool):
    path = tmp_path / "demo.jsonl"
    rows = _history()
    if not linked:
        for row in rows:
            row.pop("parentId", None)
    _write(path, [*rows, {"type": "session", "id": "unused"}])

    trace = reconstruct_openclaw_jsonl_session(path, session_ids={"demo"})
    assert trace["session_id"] == "demo"
    assert trace["total_input_tokens"] == (30 if linked else 40)
    assert reconstruct_openclaw_jsonl_session(path, session_ids={"unused"}) is None


@pytest.mark.parametrize("selected", ["demo", "later"])
def test_second_header_before_active_turn(tmp_path: Path, selected: str):
    path = tmp_path / "joined.jsonl"
    rows = _history()
    rows.insert(-1, {"type": "session", "id": "later"})
    _write(path, rows)

    with pytest.raises(ExtractionError, match="multiple OpenClaw sessions"):
        reconstruct_openclaw_jsonl_session(path, session_ids={selected})
