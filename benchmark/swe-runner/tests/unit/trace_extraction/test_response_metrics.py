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

"""Tool response metrics are preserved without repeated tokenization."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.trace_extraction.helpers import ExtractionError
from swe_runner.trace_extraction.openclaw_jsonl import reconstruct_openclaw_jsonl_session


@pytest.mark.parametrize(
    ("tool", "details", "failures"),
    [
        ("process", {"status": "completed", "exitSignal": "SIGTERM"}, 1),
        ("exec", {"exitCode": None, "exitSignal": "SIGKILL"}, 1),
        ("process", {"exitSignal": 15}, 1),
        ("exec", {"status": "failed", "exitCode": 1, "exitSignal": "SIGTERM"}, 1),
        ("process", {"exitSignal": "  ", "exitCode": 0}, 0),
        ("process", {"exitSignal": 0}, 0),
        ("exec", {"exitSignal": True}, 0),
        ("exec", {"exitCode": True}, 0),
        ("read", {"exitSignal": "SIGTERM"}, 0),
    ],
)
def test_process_exit_evidence_counts_once_per_result(
    tmp_path: Path, tool: str, details: dict[str, object], failures: int
) -> None:
    result = {"role": "toolResult", "toolName": tool, "isError": False, "details": details}
    entries = [{"type": "message", "message": result}, {"role": "assistant", "usage": {"input": 2}}]
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")

    trace = reconstruct_openclaw_jsonl_session(path)

    assert trace is not None
    assert trace["tool_result_count"] == 1
    assert trace["failed_tool_result_count"] == failures
    assert trace["steps"][0]["failed_tool_response_count"] == failures


@pytest.mark.parametrize(
    ("session_ids", "instance_ids", "window"),
    [
        ({"wanted"}, None, None),
        (None, {"other__case-1"}, (0, 100)),
        (None, None, (0, 10)),
    ],
    ids=["session", "instance", "time"],
)
@pytest.mark.parametrize("include_steps", [True, False])
def test_filtered_transcripts_do_not_require_a_tokenizer(
    tmp_path: Path,
    session_ids: set[str] | None,
    instance_ids: set[str] | None,
    window: tuple[int, int] | None,
    include_steps: bool,
) -> None:
    entries = [
        {"role": "user", "content": "Issue ID: owner__repo-17"},
        {"role": "toolResult", "content": "before", "toolName": "read"},
        {"role": "assistant", "timestamp_ns": 20, "usage": {"input": 3}},
        {"role": "toolResult", "content": "after", "toolName": "exec"},
        {"type": "session", "id": "older"},
    ]
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(map(json.dumps, entries)), encoding="utf-8")

    with patch("swe_runner.trace_extraction.openclaw_jsonl.count_tokens", side_effect=OSError("offline")) as tokenizer:
        trace = reconstruct_openclaw_jsonl_session(
            path, session_ids=session_ids, instance_ids=instance_ids, window=window, include_steps=include_steps
        )
        assert trace is None
        tokenizer.assert_not_called()
        with pytest.raises(OSError, match="offline"):
            reconstruct_openclaw_jsonl_session(path, session_ids={"older"}, include_steps=include_steps)


def test_summary_rejects_changed_transcript_during_tokenization(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    rows = [{"role": "toolResult", "content": "data"}, {"role": "assistant", "usage": {"input": 1}}]
    path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")

    def append_turn(text: str) -> int:
        with path.open("a", encoding="utf-8") as stream:
            stream.write('\n{"role":"assistant","usage":{"input":2}}\n')
        return len(text)

    with (
        patch("swe_runner.trace_extraction.openclaw_jsonl.count_tokens", side_effect=append_turn),
        pytest.raises(ExtractionError, match="session changed"),
    ):
        reconstruct_openclaw_jsonl_session(path, session_ids={"session"}, include_steps=False)


def test_response_metrics_tokenize_once_and_merge_trailing_results(tmp_path: Path) -> None:
    entries = [
        {"role": "assistant", "usage": {"input": 10, "output": 2}},
        {"role": "toolResult", "content": "first\nline", "toolName": "read", "details": {"exitCode": 1}},
        {"role": "toolResult", "content": "", "toolName": "read"},
        {"role": "assistant", "usage": {"input": 20, "output": 3}},
        {"role": "toolResult", "content": "last", "toolName": "exec", "isError": True},
    ]
    session_file = tmp_path / "session.jsonl"
    session_file.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")

    with patch("swe_runner.trace_extraction.openclaw_jsonl.count_tokens", side_effect=len) as tokenizer:
        trace = reconstruct_openclaw_jsonl_session(session_file)

    assert trace is not None
    assert trace["tool_result_count"] == 3
    assert trace["failed_tool_result_count"] == 2
    assert trace["tool_result_chars"] == 14
    assert trace["tool_result_lines"] == 3
    assert trace["tool_result_tokens_approx"] == 14
    first, last = trace["steps"]
    assert first["tool_response_count"] == 0
    assert first["tool_response_tokens_approx"] == 0
    assert last["tool_response_count"] == 3
    assert last["failed_tool_response_count"] == 2
    assert last["tool_response_chars"] == 14
    assert last["tool_response_lines"] == 3
    assert last["tool_response_tokens_approx"] == 14
    assert [item["response"] for item in last["tool_responses"]] == ["first\nline", "", "last"]
    assert [call.args[0] for call in tokenizer.call_args_list] == ["first\nline", "", "last"]

    with patch("swe_runner.trace_extraction.openclaw_jsonl.count_tokens", side_effect=len) as summary_tokenizer:
        summary = reconstruct_openclaw_jsonl_session(session_file, include_steps=False)
    assert summary == {key: value for key, value in trace.items() if key != "steps"}
    assert summary_tokenizer.call_args_list == tokenizer.call_args_list
