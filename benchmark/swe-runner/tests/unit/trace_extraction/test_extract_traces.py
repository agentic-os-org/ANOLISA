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

"""Tests for trace_extraction helpers and library entry points."""

import csv
import json
import sys
from pathlib import Path

import pytest

from swe_runner.trace_extraction import (
    analyze_trace_files,
    export,
    record_openclaw_jsonl_traces_in_window,
    write_trace_analysis_csvs,
)
from swe_runner.trace_extraction.helpers import (
    extract_issue_id,
    extract_user_text,
    ns_to_iso,
    parse_time_value,
    sanitize_path_component,
)
from swe_runner.trace_extraction.token_counting import count_tokens

# ---------------------------------------------------------------------------
# Unit tests for helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scale", [1, 1_000, 1_000_000, 1_000_000_000])
def test_numeric_epoch_respects_trace_window(tmp_path, scale):
    from swe_runner.trace_extraction.openclaw_jsonl import iter_openclaw_jsonl_traces

    sessions = tmp_path / "profile" / "agents" / "case" / "sessions"
    sessions.mkdir(parents=True)
    epoch = 1_700_000_000
    for offset in (-1, 0, 1):
        message = {"role": "assistant", "content": "done", "usage": {"input": 1}}
        event = {"type": "message", "timestamp": (epoch + offset) * scale, "message": message}
        (sessions / f"run{offset}.jsonl").write_text(json.dumps(event), encoding="utf-8")

    instant = epoch * 1_000_000_000
    traces = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=instant, end_ns=instant)
    assert [trace["session_id"] for trace in traces] == ["run0"]
    assert traces[0]["steps"][0]["timestamp_ns"] == instant


class TestNsToIso:
    def test_converts_nanoseconds(self):
        result = ns_to_iso(1_700_000_000_000_000_000)
        assert result.startswith("2023")
        assert "+00:00" in result or "Z" in result


class TestParseTimeValue:
    def test_parses_now(self):
        result = parse_time_value("now")
        assert isinstance(result, int)
        assert result > 0

    def test_parses_iso(self):
        assert parse_time_value("2026-04-21T10:45:00+08:00") == 1_776_739_500_000_000_000

    def test_parses_epoch_seconds(self):
        assert parse_time_value("10") == 10_000_000_000


class TestExtractIssueId:
    def test_finds_issue_id(self):
        text = "Some preamble\nIssue ID: django__django-12345\nMore text"
        assert extract_issue_id(text) == "django__django-12345"

    def test_returns_none_when_absent(self):
        assert extract_issue_id("no issue here") is None

    def test_returns_none_for_none_input(self):
        assert extract_issue_id(None) is None


class TestExtractUserText:
    def test_extracts_text(self):
        msgs = [{"role": "user", "parts": [{"type": "text", "content": "hello"}]}]
        assert extract_user_text(msgs) == "hello"

    def test_returns_none_when_no_user_msg(self):
        assert extract_user_text([]) is None


class TestSanitizePathComponent:
    def test_passes_safe_strings(self):
        assert sanitize_path_component("django__django-12345") == "django__django-12345"

    def test_replaces_unsafe_chars(self):
        assert sanitize_path_component("a/b c:d") == "a_b_c_d"

    def test_returns_unknown_for_empty(self):
        assert sanitize_path_component("") == "__unknown__"
        assert sanitize_path_component(None) == "__unknown__"


class TestRecordOpenClawJsonlTracesInWindow:

    def test_bom_session_header_survives_explicit_selection(self, tmp_path: Path) -> None:
        profiles = tmp_path / "profiles"
        sessions = profiles / "profile" / "agents" / "main" / "sessions"
        sessions.mkdir(parents=True)
        path = sessions / "renamed.jsonl"
        entries = [
            {"type": "session", "id": "original"},
            {"role": "user", "content": "Issue ID: demo__case-1"},
            {"role": "assistant", "content": "answer\ufefftext", "usage": {"input": 10, "output": 3}},
        ]
        payload = "\n".join(json.dumps(row, ensure_ascii=False) for row in entries).encode("utf-8-sig")
        path.write_bytes(payload)

        recorded = record_openclaw_jsonl_traces_in_window(
            0, 1, profiles_root=profiles, trace_root=tmp_path / "traces", session_ids={"original"}
        )

        assert len(recorded) == 1
        trace = json.loads(recorded[0].read_text(encoding="utf-8"))
        assert trace["session_id"] == "original"
        assert trace["steps"][0]["assistant_output"][0]["content"] == "answer\ufefftext"
        assert trace["total_input_tokens"] == 10
        assert path.read_bytes() == payload

    @pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"])
    @pytest.mark.parametrize("damage", [b"\xe4\xb8", b'{"text":"\xff"}'])
    @pytest.mark.parametrize("position", ["middle", "tail"])
    def test_damaged_utf8_does_not_discard_complete_sessions(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        damage: bytes,
        position: str,
        ending: bytes,
    ) -> None:
        profiles_root = tmp_path / "profiles"
        originals = {}
        for session_id in ("damaged", "healthy"):
            sessions = profiles_root / session_id / "agents" / "main" / "sessions"
            sessions.mkdir(parents=True)
            path = sessions / f"{session_id}.jsonl"
            entries = [
                {"type": "session", "id": session_id},
                {"role": "user", "content": f"Issue ID: {session_id}__case-1"},
                {
                    "id": "first-turn",
                    "role": "assistant",
                    "content": "完整记录",
                    "usage": {"input": 10, "output": 3},
                },
                {
                    "id": "second-turn",
                    "role": "assistant",
                    "content": "valid record after damage",
                    "usage": {"input": 20, "output": 5},
                },
            ]
            lines = [
                json.dumps(entry, ensure_ascii=False).encode("utf-8") + ending
                for entry in entries
            ]
            if session_id == "damaged":
                if position == "middle":
                    lines.insert(3, damage + ending)
                else:
                    lines.append(damage)
            payload = b"".join(lines)
            path.write_bytes(payload)
            originals[path] = payload

        recorded = record_openclaw_jsonl_traces_in_window(
            0, 1, profiles_root=profiles_root, trace_root=tmp_path / "traces"
        )
        assert len(recorded) == 2
        data = [json.loads(path.read_text(encoding="utf-8")) for path in recorded]
        assert {trace["session_id"] for trace in data} == {"damaged", "healthy"}
        for trace in data:
            assert trace["total_steps"] == 2
            assert trace["total_input_tokens"] == 30
            assert trace["total_output_tokens"] == 8
            assert trace["steps"][0]["assistant_output"][0]["content"] == "完整记录"
        assert "Skipping malformed OpenClaw JSONL line" in caplog.text
        assert f"line={4 if position == 'middle' else 5}" in caplog.text
        for path, payload in originals.items():
            assert path.read_bytes() == payload

    @pytest.mark.parametrize("separator", ["\n", "\u2028"], ids=["newline", "legacy"])
    @pytest.mark.parametrize("limit", ["integer", "nesting"])
    def test_jsonl_reader_recovers_after_decoder_limit(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, separator: str, limit: str
    ) -> None:
        from swe_runner.trace_extraction.openclaw_jsonl import _iter_jsonl

        if limit == "integer":
            digits = sys.get_int_max_str_digits()
            if not digits:
                pytest.skip("Python integer conversion limit is disabled")
            value = "1" * (digits + 1)
        else:
            value = "[" * 10_000 + "]" * 10_000

        path = tmp_path / "session.jsonl"
        records = ['{"id":"before"}', '{"data":' + value + "}", '{"id":"after"}']
        path.write_text(separator.join(records), encoding="utf-8")

        assert list(_iter_jsonl(path)) == [{"id": "before"}, {"id": "after"}]
        assert f"Skipping malformed OpenClaw JSONL line file={path} line=2 " in caplog.text

    def test_jsonl_reader_propagates_filesystem_errors(self, tmp_path: Path) -> None:
        from swe_runner.trace_extraction.openclaw_jsonl import _iter_jsonl

        with pytest.raises(FileNotFoundError):
            list(_iter_jsonl(tmp_path / "missing.jsonl"))

    def test_damaged_utf8_preserves_adjacent_splitline_records(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from swe_runner.trace_extraction.openclaw_jsonl import _iter_jsonl

        path = tmp_path / "splitlines.jsonl"
        path.write_bytes(
            '{"id":"before"}\u2028'.encode("utf-8")
            + b'{"text":"\xff"}'
            + '\u2028{"id":"after"}\n'.encode("utf-8")
        )
        assert list(_iter_jsonl(path)) == [{"id": "before"}, {"id": "after"}]
        assert "line=2" in caplog.text

    def test_records_real_openclaw_message_content_shape(self, tmp_path):
        profiles_root = tmp_path / "openclaw-profiles"
        sessions_dir = profiles_root / "pydata__xarray-5131" / "agents" / "pydata__xarray-5131" / "sessions"
        sessions_dir.mkdir(parents=True)
        session_file = sessions_dir / "session-1.jsonl"
        session_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session",
                            "id": "session-1",
                            "timestamp": "2026-04-24T15:22:05.720Z",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "user-1",
                            "timestamp": "2026-04-24T15:22:05.726Z",
                            "message": {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": "Repository: pydata/xarray\nIssue ID: pydata__xarray-5131\nBase Commit: abc",
                                    }
                                ],
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "assistant-1",
                            "timestamp": "2026-04-24T15:22:06.000Z",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "thinking", "thinking": "Need inspect."},
                                    {"type": "text", "text": "I will inspect the repo."},
                                    {"type": "toolCall", "id": "tc-1", "name": "exec", "arguments": {"cmd": "pytest"}},
                                ],
                                "usage": {"input": 100, "output": 25, "cacheRead": 10},
                                "model": "claude-sonnet-4",
                                "provider": "anthropic",
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        recorded = record_openclaw_jsonl_traces_in_window(
            parse_time_value("2026-04-24T15:22:00+00:00"),
            parse_time_value("2026-04-24T15:23:00+00:00"),
            profiles_root=profiles_root,
            trace_root=tmp_path / "traces",
        )

        assert [path.parent.name for path in recorded] == ["pydata__xarray-5131"]
        data = json.loads(recorded[0].read_text(encoding="utf-8"))
        assert data["initial_user_message"] == "Repository: pydata/xarray\nIssue ID: pydata__xarray-5131\nBase Commit: abc"
        assert data["issue_id"] == "pydata__xarray-5131"
        assert data["total_input_tokens"] == 100
        assert data["total_output_tokens"] == 25
        assert data["total_cache_read_tokens"] == 10
        assert data["models"] == ["claude-sonnet-4"]
        assert data["providers"] == ["anthropic"]
        assert data["steps"][0]["assistant_output"] == [
            {"type": "reasoning", "content": "Need inspect."},
            {"type": "text", "content": "I will inspect the repo."},
            {"type": "tool_call", "id": "tc-1", "name": "exec", "arguments": {"cmd": "pytest"}},
        ]

    def test_records_openclaw_assistant_steps_with_zero_usage(self, tmp_path):
        profiles_root = tmp_path / "openclaw-profiles"
        sessions_dir = profiles_root / "astropy__astropy-12907" / "agents" / "astropy__astropy-12907" / "sessions"
        sessions_dir.mkdir(parents=True)
        session_file = sessions_dir / "session-1.jsonl"
        session_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session",
                            "id": "session-1",
                            "timestamp": "2026-04-24T00:00:00+00:00",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "user-1",
                            "timestamp": "2026-04-24T00:00:01+00:00",
                            "message": {
                                "role": "user",
                                "content": [{"type": "text", "text": "Issue ID: astropy__astropy-12907\n"}],
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "assistant-1",
                            "timestamp": "2026-04-24T00:00:02+00:00",
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "text", "text": "I will inspect the repo."}],
                                "usage": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                                "model": "qwen3.6-plus",
                                "provider": "bailian",
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        recorded = record_openclaw_jsonl_traces_in_window(
            parse_time_value("2026-04-24T00:00:00+00:00"),
            parse_time_value("2026-04-24T00:00:10+00:00"),
            profiles_root=profiles_root,
            trace_root=tmp_path / "traces",
        )

        assert [path.parent.name for path in recorded] == ["astropy__astropy-12907"]
        data = json.loads(recorded[0].read_text(encoding="utf-8"))
        assert data["total_steps"] == 1
        assert data["total_input_tokens"] == 0
        assert data["total_output_tokens"] == 0
        assert data["steps"][0]["assistant_output"] == [{"type": "text", "content": "I will inspect the repo."}]

    def test_records_session_jsonl_and_sums_usage(self, tmp_path):
        profiles_root = tmp_path / "openclaw-profiles"
        sessions_dir = profiles_root / "django__django-12345" / "agents" / "django__django-12345" / "sessions"
        sessions_dir.mkdir(parents=True)
        session_file = sessions_dir / "session-1.jsonl"
        session_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session",
                            "id": "session-1",
                            "timestamp": "2026-04-24T00:00:00+00:00",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "user-1",
                            "role": "user",
                            "timestamp": "2026-04-24T00:00:01+00:00",
                            "parts": [
                                {
                                    "type": "text",
                                    "content": "Fix it\nIssue ID: django__django-12345\nThanks",
                                }
                            ],
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "assistant-1",
                            "role": "assistant",
                            "timestamp": "2026-04-24T00:00:02+00:00",
                            "model": "gpt-5.2",
                            "provider": "openai",
                                "usage": {
                                    "input": 100,
                                    "output": 25,
                                    "cacheRead": 10,
                                    "cacheWrite": 5,
                                    "reasoningTokens": 3,
                                    "totalTokens": 128,
                                    "cost": 0.001,
                                },
                            "parts": [{"type": "text", "content": "I will inspect the repo."}],
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "assistant-2",
                            "role": "assistant",
                            "timestamp": "2026-04-24T00:00:03+00:00",
                            "model": "gpt-5.2",
                            "provider": "openai",
                            "usage": {
                                "input_tokens": 200,
                                "output_tokens": 50,
                                "reasoning_tokens": 4,
                                "total_tokens": 254,
                            },
                            "parts": [
                                {"type": "tool_call", "id": "tc-1", "name": "exec", "arguments": {"cmd": "pytest"}},
                                {"type": "tool_call", "id": "tc-2", "name": "read", "arguments": {"path": "file.py"}},
                                {"type": "tool_call", "id": "tc-3", "name": "edit", "arguments": {"path": "file.py"}},
                            ],
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        recorded = record_openclaw_jsonl_traces_in_window(
            parse_time_value("2026-04-24T00:00:00+00:00"),
            parse_time_value("2026-04-24T00:00:10+00:00"),
            profiles_root=profiles_root,
            trace_root=tmp_path / "traces",
        )

        assert [path.parent.name for path in recorded] == ["django__django-12345"]
        data = json.loads(recorded[0].read_text(encoding="utf-8"))
        assert data["source"] == "openclaw-jsonl"
        assert data["session_id"] == "session-1"
        assert data["issue_id"] == "django__django-12345"
        assert data["total_input_tokens"] == 300
        assert data["total_output_tokens"] == 75
        assert data["total_cache_read_tokens"] == 10
        assert data["total_cache_write_tokens"] == 5
        assert data["total_reasoning_tokens"] == 7
        assert data["total_reported_tokens"] == 382
        assert data["max_step_input_tokens"] == 200
        assert data["max_step_output_tokens"] == 50
        assert data["models"] == ["gpt-5.2"]
        assert data["providers"] == ["openai"]
        assert data["total_steps"] == 2
        assert data["llm_turn_count"] == 2
        assert data["tool_call_count"] == 3
        assert data["tool_call_counts"] == {"edit": 1, "exec": 1, "read": 1}
        assert data["exec_command_count"] == 1
        assert data["pytest_command_count"] == 1
        assert data["file_read_tool_count"] == 1
        assert data["file_edit_tool_count"] == 1
        assert data["steps"][1]["tool_call_count"] == 3
        assert data["steps"][1]["assistant_output"][0]["name"] == "exec"
        assert data["steps"][0]["reasoning_tokens"] == 3
        assert data["steps"][1]["total_tokens"] == 254

    def test_attaches_openclaw_tool_results_to_next_model_step(self, tmp_path):
        profiles_root = tmp_path / "openclaw-profiles"
        sessions_dir = profiles_root / "astropy__astropy-12907" / "agents" / "astropy__astropy-12907" / "sessions"
        sessions_dir.mkdir(parents=True)
        session_file = sessions_dir / "session-1.jsonl"
        session_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session",
                            "id": "session-1",
                            "timestamp": "2026-04-24T00:00:00+00:00",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "user-1",
                            "timestamp": "2026-04-24T00:00:01+00:00",
                            "message": {
                                "role": "user",
                                "content": [{"type": "text", "text": "Issue ID: astropy__astropy-12907\n"}],
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "assistant-1",
                            "timestamp": "2026-04-24T00:00:02+00:00",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "toolCall",
                                        "id": "call-1",
                                        "name": "exec",
                                        "arguments": {"command": "grep -n foo file.py"},
                                    }
                                ],
                                "usage": {"input": 100, "output": 25},
                                "model": "gpt-5.2",
                                "provider": "openai",
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "tool-1",
                            "timestamp": "2026-04-24T00:00:03+00:00",
                            "message": {
                                "role": "toolResult",
                                "toolCallId": "call-1",
                                "toolName": "exec",
                                "content": [{"type": "text", "text": "12: foo = 1"}],
                                "details": {
                                    "status": "completed",
                                    "exitCode": 0,
                                    "durationMs": 47,
                                    "aggregated": "12: foo = 1",
                                },
                                "isError": False,
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "tool-2",
                            "timestamp": "2026-04-24T00:00:03.500+00:00",
                            "message": {
                                "role": "toolResult",
                                "toolCallId": "call-err",
                                "toolName": "exec",
                                "content": [{"type": "text", "text": "boom"}],
                                "details": {
                                    "status": "failed",
                                    "exitCode": 2,
                                    "durationMs": 11,
                                    "aggregated": "boom",
                                },
                                "isError": True,
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "assistant-2",
                            "timestamp": "2026-04-24T00:00:04+00:00",
                            "message": {
                                "role": "assistant",
                                "content": [{"type": "text", "text": "Found it."}],
                                "usage": {"input": 200, "output": 50},
                                "model": "gpt-5.2",
                                "provider": "openai",
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        recorded = record_openclaw_jsonl_traces_in_window(
            parse_time_value("2026-04-24T00:00:00+00:00"),
            parse_time_value("2026-04-24T00:00:10+00:00"),
            profiles_root=profiles_root,
            trace_root=tmp_path / "traces",
        )

        data = json.loads(recorded[0].read_text(encoding="utf-8"))
        expected_response = "12: foo = 1"
        failed_response = "boom"
        assert data["tool_result_count"] == 2
        assert data["failed_tool_result_count"] == 1
        assert data["tool_result_counts"] == {"exec": 2}
        assert data["tool_result_chars"] == len(expected_response) + len(failed_response)
        assert data["tool_result_lines"] == 2
        assert data["tool_result_tokens_approx"] == count_tokens(expected_response) + count_tokens(failed_response)
        assert data["search_command_count"] == 1
        assert data["steps"][1]["tool_responses"] == [
            {
                "tool_call_id": "call-1",
                "tool_name": "exec",
                "response": expected_response,
                "is_error": False,
                "details": {
                    "status": "completed",
                    "exitCode": 0,
                    "durationMs": 47,
                    "aggregated": "12: foo = 1",
                },
            },
            {
                "tool_call_id": "call-err",
                "tool_name": "exec",
                "response": failed_response,
                "is_error": True,
                "details": {
                    "status": "failed",
                    "exitCode": 2,
                    "durationMs": 11,
                    "aggregated": failed_response,
                },
            }
        ]
        assert data["steps"][1]["tool_response_count"] == 2
        assert data["steps"][1]["failed_tool_response_count"] == 1
        assert data["steps"][1]["tool_response_chars"] == len(expected_response) + len(failed_response)
        assert data["steps"][1]["tool_response_tokens_approx"] == count_tokens(expected_response) + count_tokens(
            failed_response
        )

    def test_records_only_matching_openclaw_session_ids(self, tmp_path):
        profiles_root = tmp_path / "openclaw-profiles"
        sessions_dir = profiles_root / "django__django-12345" / "agents" / "django__django-12345" / "sessions"
        sessions_dir.mkdir(parents=True)

        def write_session(session_id: str) -> None:
            (sessions_dir / f"{session_id}.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "type": "session",
                                "id": session_id,
                                "timestamp": "2026-04-24T00:00:00+00:00",
                            }
                        ),
                        json.dumps(
                            {
                                "type": "message",
                                "id": f"user-{session_id}",
                                "role": "user",
                                "timestamp": "2026-04-24T00:00:01+00:00",
                                "parts": [{"type": "text", "content": "Issue ID: django__django-12345\n"}],
                            }
                        ),
                        json.dumps(
                            {
                                "type": "message",
                                "id": f"assistant-{session_id}",
                                "role": "assistant",
                                "timestamp": "2026-04-24T00:00:02+00:00",
                                "usage": {"input_tokens": 100, "output_tokens": 25},
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

        write_session("session-keep")
        write_session("session-skip")

        recorded = record_openclaw_jsonl_traces_in_window(
            parse_time_value("2026-04-24T00:00:00+00:00"),
            parse_time_value("2026-04-24T00:00:10+00:00"),
            profiles_root=profiles_root,
            trace_root=tmp_path / "traces",
            session_ids={"session-keep"},
        )

        assert len(recorded) == 1
        data = json.loads(recorded[0].read_text(encoding="utf-8"))
        assert data["session_id"] == "session-keep"

    def test_records_matching_local_profile_dir_and_session_id(self, tmp_path):
        profiles_root = tmp_path / "openclaw-profiles"
        profile_dir = profiles_root / "astropy__astropy-12907"
        sessions_dir = profile_dir / "agents" / "astropy__astropy-12907" / "sessions"
        sessions_dir.mkdir(parents=True)
        session_id = "astropy__astropy-12907-a4c55ad4"
        (sessions_dir / f"{session_id}.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session",
                            "id": session_id,
                            "timestamp": "2026-04-24T00:00:00+00:00",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "user-1",
                            "role": "user",
                            "timestamp": "2026-04-24T00:00:01+00:00",
                            "parts": [{"type": "text", "content": "Fix this case.\n"}],
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "id": "assistant-1",
                            "role": "assistant",
                            "timestamp": "2026-04-24T00:00:02+00:00",
                            "usage": {"input_tokens": 100, "output_tokens": 25},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        recorded = record_openclaw_jsonl_traces_in_window(
            parse_time_value("2026-04-24T00:00:00+00:00"),
            parse_time_value("2026-04-24T00:00:10+00:00"),
            profiles_root=None,
            profile_dirs=[profile_dir],
            trace_root=tmp_path / "traces",
            session_ids={session_id},
        )

        assert len(recorded) == 1
        data = json.loads(recorded[0].read_text(encoding="utf-8"))
        assert data["session_id"] == session_id
        assert data["issue_id"] == "astropy__astropy-12907"


class TestTraceAnalysis:
    @pytest.mark.parametrize(
        ("models", "expected"),
        [("model-1", "model-1"), ([None, "model-2", 7], "model-2"), (42, "fallback"), ([" "], "fallback")],
    )
    def test_model_labels_survive_non_list_metadata(self, tmp_path, models, expected):
        directory = tmp_path / "case"
        directory.mkdir()
        trace = {"models": models, "model": "fallback"}
        (directory / "trace1.json").write_text(json.dumps(trace), encoding="utf-8")
        rows, _ = analyze_trace_files(tmp_path)
        assert rows[0]["model"] == expected

    def test_analyze_trace_files_returns_per_trace_and_summary_rows(self, tmp_path):
        trace_root = tmp_path / "traces"
        case_dir = trace_root / "django__django-12345"
        case_dir.mkdir(parents=True)

        (case_dir / "trace1.json").write_text(
            json.dumps(
                {
                    "session_id": "sess-1",
                    "models": ["claude-3-7-sonnet"],
                    "total_input_tokens": 100,
                    "total_output_tokens": 50,
                    "total_steps": 3,
                }
            ),
            encoding="utf-8",
        )
        (case_dir / "trace2.json").write_text(
            json.dumps(
                {
                    "session_id": "sess-2",
                    "models": ["claude-3-7-sonnet", "claude-3-5-haiku"],
                    "total_input_tokens": 200,
                    "total_output_tokens": 80,
                    "total_steps": 5,
                }
            ),
            encoding="utf-8",
        )

        per_trace_rows, per_instance_rows = analyze_trace_files(trace_root, trim_ratio=0.1)

        assert per_trace_rows[0]["instance_id"] == "django__django-12345"
        assert per_trace_rows[0]["task_id"] == "sess-1"
        assert per_trace_rows[0]["model"] == "claude-3-7-sonnet"
        assert per_trace_rows[0]["total_input_tokens"] == 100
        assert per_trace_rows[0]["total_output_tokens"] == 50
        assert per_trace_rows[0]["total_steps"] == 3
        assert "tool_call_count" not in per_trace_rows[0]
        assert "tool_call_counts" not in per_trace_rows[0]
        assert per_trace_rows[1]["task_id"] == "sess-2"
        assert per_trace_rows[1]["model"] == "claude-3-7-sonnet;claude-3-5-haiku"
        assert per_trace_rows[1]["total_input_tokens"] == 200
        assert per_trace_rows[1]["total_output_tokens"] == 80
        assert per_trace_rows[1]["total_steps"] == 5

        assert len(per_instance_rows) == 1
        summary = per_instance_rows[0]
        assert summary["instance_id"] == "django__django-12345"
        assert summary["execution_count"] == 2
        assert summary["avg_steps"] == "4.00"
        assert summary["min_steps"] == 3
        assert summary["max_steps"] == 5
        assert summary["avg_input_tokens"] == "150.00"
        assert summary["avg_output_tokens"] == "65.00"
        assert summary["avg_total_tokens"] == "215.00"
        assert summary["trimmed_avg_input_tokens"] == "150.00"
        assert summary["trimmed_avg_output_tokens"] == "65.00"
        assert summary["trimmed_avg_total_tokens"] == "215.00"
        assert summary["min_total_tokens"] == 150
        assert summary["max_total_tokens"] == 280
        assert "avg_tool_call_count" not in summary
        assert "tool_call_counts" not in summary

    def test_analyze_trace_files_can_include_metrics(self, tmp_path):
        trace_root = tmp_path / "traces"
        case_dir = trace_root / "django__django-12345"
        case_dir.mkdir(parents=True)
        (case_dir / "trace1.json").write_text(
            json.dumps(
                {
                    "session_id": "sess-1",
                    "models": ["claude-3-7-sonnet"],
                    "total_input_tokens": 100,
                    "total_output_tokens": 50,
                    "total_steps": 3,
                }
            ),
            encoding="utf-8",
        )

        per_trace_rows, per_instance_rows = analyze_trace_files(trace_root, trim_ratio=0.1, include_metrics=True)

        assert per_trace_rows[0]["tool_call_count"] == 0
        assert per_trace_rows[0]["tool_call_counts"] == "{}"
        assert per_trace_rows[0]["llm_turn_count"] == 0
        metrics_summary = per_instance_rows[0]
        assert metrics_summary["avg_tool_call_count"] == "0.00"
        assert metrics_summary["tool_call_counts"] == "{}"

    def test_analyze_trace_files_falls_back_to_step_models(self, tmp_path):
        trace_root = tmp_path / "traces"
        case_dir = trace_root / "django__django-99999"
        case_dir.mkdir(parents=True)
        (case_dir / "trace1.json").write_text(
            json.dumps(
                {
                    "session_id": "sess-step-model",
                    "steps": [
                        {"model": "claude-3-7-sonnet"},
                        {"model": "claude-3-7-sonnet"},
                        {"model": "claude-3-5-haiku"},
                    ],
                    "total_input_tokens": 10,
                    "total_output_tokens": 5,
                    "total_steps": 3,
                }
            ),
            encoding="utf-8",
        )

        per_trace_rows, _ = analyze_trace_files(trace_root, trim_ratio=0.1)

        assert len(per_trace_rows) == 1
        assert per_trace_rows[0]["instance_id"] == "django__django-99999"
        assert per_trace_rows[0]["task_id"] == "sess-step-model"
        assert per_trace_rows[0]["model"] == "claude-3-7-sonnet;claude-3-5-haiku"
        assert per_trace_rows[0]["total_input_tokens"] == 10
        assert per_trace_rows[0]["total_output_tokens"] == 5
        assert per_trace_rows[0]["total_steps"] == 3
        assert "llm_turn_count" not in per_trace_rows[0]

    def test_write_trace_analysis_csvs_writes_expected_files(self, tmp_path):
        trace_root = tmp_path / "traces"
        output_dir = tmp_path / "analysis"
        case_dir = trace_root / "astropy__astropy-1"
        case_dir.mkdir(parents=True)
        (case_dir / "trace1.json").write_text(
            json.dumps(
                {
                    "session_id": "sess-1",
                    "models": ["gpt-4.1"],
                    "total_input_tokens": 12,
                    "total_output_tokens": 8,
                    "total_steps": 2,
                }
            ),
            encoding="utf-8",
        )

        detail_dir, summary_csv = write_trace_analysis_csvs(trace_root=trace_root, output_dir=output_dir)

        assert detail_dir.exists()
        assert summary_csv.exists()
        detail_csv = detail_dir / "astropy__astropy-1.csv"
        metrics_csv = output_dir / "trace_metrics" / "trace_metrics.csv"
        assert detail_csv.exists()
        assert metrics_csv.exists()

        with open(detail_csv, encoding="utf-8", newline="") as f:
            detail_header = next(csv.reader(f))
        with open(summary_csv, encoding="utf-8", newline="") as f:
            summary_header = next(csv.reader(f))
        with open(metrics_csv, encoding="utf-8", newline="") as f:
            metrics_header = next(csv.reader(f))

        assert detail_header == ["用例ID", "任务ID", "模型", "总输入Token数", "总输出Token数", "总执行步数"]
        assert summary_header == [
            "用例ID",
            "执行次数",
            "平均执行步骤数",
            "最小执行步骤数",
            "最大执行步骤数",
            "平均输入Token数",
            "平均输出Token数",
            "平均总Token数",
            "截尾平均输入Token数",
            "截尾平均输出Token数",
            "截尾平均总Token数",
            "最小总Token数",
            "最大总Token数",
        ]
        assert "工具结果近似Token数" in metrics_header
        assert "工具结果近似Token数" not in detail_header
        assert "平均工具结果近似Token数" not in summary_header

    def test_csv_export_localizes_rows_as_the_writer_consumes_them(self, tmp_path, monkeypatch):
        traces = tmp_path / "traces"
        for instance in ("first", "second"):
            case = traces / instance
            case.mkdir(parents=True)
            for index in range(2):
                (case / f"trace{index}.json").write_text("{}", encoding="utf-8")

        # Check the order of production and consumption without a memory threshold.
        localize = export._localized_row
        writerows = csv.DictWriter.writerows
        pending = 0

        def count_row(row, columns):
            nonlocal pending
            pending += 1
            return localize(row, columns)

        def check_rows(writer, rows):
            def consume():
                nonlocal pending
                for row in rows:
                    assert pending == 1
                    pending -= 1
                    yield row

            writerows(writer, consume())

        monkeypatch.setattr(export, "_localized_row", count_row)
        monkeypatch.setattr(csv.DictWriter, "writerows", check_rows)
        output = tmp_path / "analysis"
        write_trace_analysis_csvs(traces, output)
        with (output / "trace_metrics" / "trace_metrics.csv").open(encoding="utf-8", newline="") as stream:
            rows = list(csv.reader(stream))
        assert [row[0] for row in rows[1:]] == ["first", "first", "second", "second"]

    def test_analyze_trace_files_can_limit_to_selected_files(self, tmp_path):
        trace_root = tmp_path / "traces"
        keep_dir = trace_root / "keep__case-1"
        skip_dir = trace_root / "skip__case-2"
        keep_dir.mkdir(parents=True)
        skip_dir.mkdir(parents=True)
        keep_file = keep_dir / "trace1.json"
        keep_file.write_text(
            json.dumps(
                {
                    "session_id": "sess-keep",
                    "models": ["gpt-4.1"],
                    "total_input_tokens": 10,
                    "total_output_tokens": 5,
                    "total_steps": 2,
                }
            ),
            encoding="utf-8",
        )
        (skip_dir / "trace1.json").write_text(
            json.dumps(
                {
                    "session_id": "sess-skip",
                    "models": ["gpt-4.1"],
                    "total_input_tokens": 99,
                    "total_output_tokens": 88,
                    "total_steps": 7,
                }
            ),
            encoding="utf-8",
        )

        per_trace_rows, per_instance_rows = analyze_trace_files(trace_root, trace_files=[keep_file])

        assert len(per_trace_rows) == 1
        assert per_trace_rows[0]["instance_id"] == "keep__case-1"
        assert len(per_instance_rows) == 1
        assert per_instance_rows[0]["instance_id"] == "keep__case-1"

    def test_write_trace_analysis_csvs_clears_stale_detail_csvs(self, tmp_path):
        trace_root = tmp_path / "traces"
        output_dir = tmp_path / "analysis"
        case_dir = trace_root / "astropy__astropy-1"
        case_dir.mkdir(parents=True)
        trace_file = case_dir / "trace1.json"
        trace_file.write_text(
            json.dumps(
                {
                    "session_id": "sess-1",
                    "models": ["gpt-4.1"],
                    "total_input_tokens": 12,
                    "total_output_tokens": 8,
                    "total_steps": 2,
                }
            ),
            encoding="utf-8",
        )

        stale_detail_dir = output_dir / "trace_details"
        stale_detail_dir.mkdir(parents=True)
        stale_file = stale_detail_dir / "stale__case.csv"
        stale_file.write_text("stale", encoding="utf-8")

        detail_dir, _ = write_trace_analysis_csvs(trace_root=trace_root, output_dir=output_dir)

        assert detail_dir.exists()
        assert not stale_file.exists()
        assert (detail_dir / "astropy__astropy-1.csv").exists()


@pytest.mark.parametrize("invalid", [True, float("inf"), float("nan")])
def test_usage_skips_invalid_numbers_before_valid_aliases(invalid):
    from swe_runner.trace_extraction.openclaw_jsonl import _normalize_usage

    usage = _normalize_usage(
        {"input": invalid, "input_tokens": 17, "cost": invalid, "estimatedCost": 0.25}
    )
    assert usage == {"input_tokens": 17, "cost": 0.25}


@pytest.mark.parametrize(
    ("envelope", "expected"),
    [({}, (31, 12)), (None, (31, 12)), ({"input": 0}, (0, 0)), ({"input": 5, "output": 7}, (5, 7))],
)
def test_openclaw_message_usage_beneath_envelope(tmp_path: Path, envelope, expected) -> None:
    from swe_runner.trace_extraction.openclaw_jsonl import reconstruct_openclaw_jsonl_session

    path = tmp_path / "session.jsonl"
    message = {"role": "assistant", "usage": {"input": 31, "output": 12}}
    event = {"type": "message", "message": message, "usage": envelope}
    path.write_text(json.dumps(event) + "\n", encoding="utf-8")
    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["llm_turn_count"] == 1
    assert (trace["total_input_tokens"], trace["total_output_tokens"]) == expected


def test_empty_usage_preserves_cost_and_ignores_non_model_messages(tmp_path: Path) -> None:
    from swe_runner.trace_extraction.openclaw_jsonl import reconstruct_openclaw_jsonl_session

    path = tmp_path / "session.jsonl"
    usage = {"input": 7, "cost": 0.25, "model": "m", "provider": "p"}
    events = [{"usage": {}, "message": {"role": role, "usage": usage}} for role in ("user", "assistant")]
    events.append({"role": "assistant", "usage": {"input": 3, "cost": 0.5}})
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["llm_turn_count"] == 2
    assert trace["total_input_tokens"] == 10
    assert trace["total_cost"] == 0.75
    assert trace["models"] == ["m"]
    assert trace["providers"] == ["p"]


@pytest.mark.parametrize(
    "ambiguous",
    [
        '{"usage":{"input":3,"input":900}}',
        '{"usage":{"input":3},"usage":{"output":900}}',
        '{"message":{"role":"user","role":"assistant","usage":{"input":900}}}',
    ],
)
def test_duplicate_session_fields_cannot_replace_usage(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, ambiguous: str
) -> None:
    from swe_runner.trace_extraction.openclaw_jsonl import reconstruct_openclaw_jsonl_session

    path = tmp_path / "session.jsonl"
    lines = ['{"usage":{"input":7}}', ambiguous, '{"usage":{"input":8}}']
    path.write_text("\n".join(lines), encoding="utf-8")
    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["total_steps"] == 2
    assert trace["total_input_tokens"] == 15
    assert trace["total_output_tokens"] == 0
    assert "line=2" in caplog.text
    assert "duplicate" in caplog.text


def test_usage_overflow_does_not_break_trace_export():
    from swe_runner.trace_extraction.openclaw_jsonl import _normalize_usage

    usage = _normalize_usage(json.loads('{"input":1e400,"output":3,"cost":1e400}'))
    assert usage == {"input_tokens": 0, "output_tokens": 3}
    json.dumps(usage, allow_nan=False)


def test_unrepresentable_integer_cost_uses_valid_estimate():
    from swe_runner.trace_extraction.openclaw_jsonl import _normalize_usage

    assert _normalize_usage({"cost": 10**400, "estimated_cost": 0.0}) == {"cost": 0.0}


@pytest.mark.parametrize(
    ("status", "exit_code", "flag", "expected"),
    [
        ("failed", None, False, 1),
        ("error", None, False, 1),
        ("failed", 1, True, 1),
        ("completed", 2, False, 1),
        ("completed", 0, False, 0),
        ("running", None, False, 0),
        ([], None, False, 0),
    ],
)
def test_failure_evidence_counts_once_per_tool_result(tmp_path, status, exit_code, flag, expected):
    from swe_runner.trace_extraction.openclaw_jsonl import reconstruct_openclaw_jsonl_session

    details = {"status": status}
    if exit_code is not None:
        details["exitCode"] = exit_code
    result = {"role": "toolResult", "toolName": "exec", "isError": flag, "details": details}
    next_turn = {"role": "assistant", "usage": {"input": 2}}
    path = tmp_path / "case.jsonl"
    path.write_text(json.dumps(result) + "\n" + json.dumps(next_turn), encoding="utf-8")
    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["tool_result_count"] == 1
    assert trace["failed_tool_result_count"] == expected
    assert trace["steps"][0]["failed_tool_response_count"] == expected


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_blank_issue_id_uses_agent_instead_of_next_prompt_field(tmp_path, newline):
    from swe_runner.trace_extraction.openclaw_jsonl import reconstruct_openclaw_jsonl_session

    path = tmp_path / "agents" / "django__django-12345" / "sessions" / "run.jsonl"
    path.parent.mkdir(parents=True)
    prompt = f"Repository: django/django{newline}Issue ID: \t{newline}Base Commit: abc"
    messages = [
        {"role": "user", "content": prompt},
        {"role": "assistant", "content": "done", "usage": {"input": 1}},
    ]
    path.write_text("\n".join(json.dumps({"type": "message", "message": msg}) for msg in messages))

    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["issue_id"] == "django__django-12345"
    assert extract_issue_id(prompt) is None


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('echo "run pytest here"', (0, 0, 0)),
        (".venv/bin/pytest -q", (1, 0, 0)),
        ("/opt/bin/py\\\ntest -q && /usr/bin/git \\\n  diff", (1, 1, 0)),
        ("./bin/py.test tests && /usr/bin/rg TODO", (1, 0, 1)),
        ('"/path with spaces/bin/pytest" -q', (1, 0, 0)),
        ("/usr/bin/git -C src diff --stat", (0, 1, 0)),
        ("bash -lc 'cd src && ../bin/git diff | /bin/grep TODO'", (0, 1, 1)),
        ("cat .venv/bin/pytest /bin/rg /usr/bin/git diff", (0, 0, 0)),
        ("printf '%s' '/bin/pytest -q' && cat /usr/bin/grep", (0, 0, 0)),
        ("TOOL=/bin/pytest make && /opt/notgit diff", (0, 0, 0)),
        ("./env=dev/bin/pytest -q", (1, 0, 0)),
        ("TOOL+=/bin/pytest make && tools[0]=/bin/grep", (0, 0, 0)),
        ("'/tools/git diff' --stat", (0, 0, 0)),
        (r"/tools\ root/bin/pytest -q", (1, 0, 0)),
        ('cat <"/tmp/pytest"', (0, 0, 0)),
        ("/bin/echo git diff", (0, 0, 0)),
        ('"/local tools/which" pytest && /usr/bin/which rg', (0, 0, 0)),
        ("command -v .venv/bin/pytest && .venv/bin/pytest -q", (1, 0, 0)),
        ("2>/tmp/pytest", (0, 0, 0)),
        ("cat >/tmp/pytest", (0, 0, 0)),
        ("./bin/pytest-helper -q || ./bin/grep.py TODO", (0, 0, 0)),
        ("git -C /workspace diff --stat", (0, 1, 0)),
        ("git -C src \\\n  diff --stat", (0, 1, 0)),
        ("git -C src \\\n  diff --stat # inspect", (0, 1, 0)),
        ("py\\\ntest -q && git di\\\nff && r\\\ng TODO", (1, 1, 1)),
        ("bash -lc 'py\\\ntest -q # rg TODO'", (1, 0, 0)),
        ("git\\\ndiff", (0, 0, 0)),
        ("git\ndiff", (0, 0, 0)),
        ("git \\\\\ndiff", (0, 0, 0)),
        ("printf '%s' 'py\\\ntest -q && git diff'", (0, 0, 0)),
        ('git -C "work tree" --no-pager -c color.ui=false diff', (0, 1, 0)),
        ("bash -lc 'git -C ../repo -C src diff --cached'", (0, 1, 0)),
        ("git -C diff status", (0, 0, 0)),
        ("git -C /repo show -- diff", (0, 0, 0)),
        ("printf '%s' 'git -C /repo diff'", (0, 0, 0)),
        ("printf '%s' 'example git diff now'", (0, 0, 0)),
        ('echo "use rg foo"', (0, 0, 0)),
        ('echo "example ; pytest -q" && git diff', (0, 1, 0)),
        ("python -m pytest -q || printf 'try grep next'", (1, 0, 0)),
        ("printf 'try git diff first'\nrg -n error", (0, 0, 1)),
        ("printf '%s' <( git diff --stat )", (0, 1, 0)),
        ("printf '%s' <(git diff)", (0, 1, 0)),
        ("echo >(pytest -q) <(rg -n needle)", (1, 0, 1)),
        ("printf '%s' '<( git diff --stat )'", (0, 0, 0)),
        ('echo "example >( pytest -q )"', (0, 0, 0)),
        ("printf '%s' <(echo 'try pytest'; git diff) 'try rg later'", (0, 1, 0)),
        ("printf '%s' <(git diff) && grep needle", (0, 1, 1)),
        ("cat <(git diff)", (0, 1, 0)),
        ("pytest>pytest.log", (1, 0, 0)),
        ("git diff>changes.patch", (0, 1, 0)),
        ("rg<words.txt PATTERN", (0, 0, 1)),
        ("python -m pytest>>log && git -C src diff>patch && grep<log FAIL", (1, 1, 1)),
        ("sh -c 'pytest>log' && git diff>rg", (1, 1, 0)),
        ("echo>log pytest", (0, 0, 0)),
        ("printf>log git diff", (0, 0, 0)),
        ("echo>log rg", (0, 0, 0)),
        ("which>>log pytest && command -v>log rg", (0, 0, 0)),
        ("echo>&2 pytest && printf &>log git diff", (0, 0, 0)),
        ("cat>pytest && cat>> rg && cat < grep", (0, 0, 0)),
        ("pytest2>log && git different>out && rgrep<in", (0, 0, 0)),
        (r"""pytest\>log && git diff'>'out && rg"<"in""", (0, 0, 0)),
        ("pytest<(pwd) && rg>(pwd)", (0, 0, 0)),
        ('cat <(pwd) "git diff"', (0, 0, 0)),
        ("printf %s <(git diff)", (0, 1, 0)),
        ("cat <(pwd) 'git diff --stat'", (0, 0, 0)),
        ('cat <(pwd) "pytest -q" "rg file"', (0, 0, 0)),
        ('cat <(pwd) "run git diff now" && pytest', (1, 0, 0)),
        ('cat <(pwd) "git diff" && git diff', (0, 1, 0)),
        ('cat <(pwd) "git" "diff"', (0, 0, 0)),
        ('cat <(pwd) ";" "rg" foo', (0, 0, 0)),
        ('cat <(pwd) "example ; grep needle" && printf %s <(git diff)', (0, 1, 0)),
        (r"cat <(pwd) git\ diff", (0, 0, 0)),
        ("cat <(sh -c 'pwd; git diff --stat')", (0, 1, 0)),
        ('echo <(bash -lc "cd repo && pytest -q")', (1, 0, 0)),
        ("cat >( /bin/sh -c 'pwd; grep needle' )", (0, 0, 1)),
        ("cat <(sh -c 'git diff') <(bash -c 'pytest -q')", (1, 1, 0)),
        ("cat <(bash -c 'echo example git diff now')", (0, 0, 0)),
        ("cat <(pwd) 'sh -c git diff --stat'", (0, 0, 0)),
        ("cat <(pwd) && sh -c 'pwd' 'example git diff now'", (0, 0, 0)),
        ("cat <(pwd) && sh -c 'rg file' && printf 'try pytest'", (0, 0, 1)),
        ("cat > README.md <<\\EOF\npytest -q\ngit diff\nrg example\nEOF", (0, 0, 0)),
        ("cat <<-\\DOC\n\tpytest\n\tDOC\ngit diff", (0, 1, 0)),
        ("cat <<E\\OF\nrg TODO\nEOF\npytest", (1, 0, 0)),
        ("cat <<E'OF'\ngit diff\nEOF", (0, 0, 0)),
        ("cat <<'pytest'\nnote\npytest", (0, 0, 0)),
        ("cat <<\\TXT; sh <<\\CODE\npytest\nTXT\nrg file\nCODE", (0, 0, 1)),
        ("cat <<\\DOC\npytest\n", (1, 0, 0)),
        ("cat <<DOC\n$(git diff)\nDOC", (0, 1, 0)),
        ("cat > README.md <<'DOC'\npytest -q\ngit diff --stat\nrg TODO src\nDOC", (0, 0, 0)),
        ("cat>README.md <<'DOC'\npytest -q\nDOC", (0, 0, 0)),
        ("cat>>README.md <<'DOC'\npytest -q\nDOC", (0, 0, 0)),
        ("cat<README.md <<'DOC'\npytest -q\nDOC", (0, 0, 0)),
        ("cat > README.md <<'DOC'\npytest -q\ngit diff --stat\nrg TODO src\nDOC\npytest -q", (1, 0, 0)),
        ("pytest -q && cat <<'DOC'\nrg TODO src\nDOC\ngit diff --stat", (1, 1, 0)),
        ("cat <<'DOC' # <<'OTHER'\npytest -q\nDOC", (0, 0, 0)),
        ("cat <<'DOC'\npytest -q\nDOC\ngit diff --stat", (0, 1, 0)),
        ("cat <<-'DOC'\n\tpytest -q\n\tgit diff --stat\n\tDOC\nrg TODO src", (0, 0, 1)),
        ('cat <<"DOC"\npytest -q\nDOC', (0, 0, 0)),
        ("cat <<'ONE' <<'TWO'\npytest -q\nONE\ngit diff --stat\nTWO\nrg TODO src", (0, 0, 1)),
        ("sh <<'DOC'\npytest -q\ngit diff --stat\nrg TODO src\nDOC", (1, 1, 1)),
        ("sh <<'SCRIPT'; cat <<'DOC'\npytest -q\nSCRIPT\nliteral docs\nDOC", (1, 0, 0)),
        ("cat <<'DOC'; sh <<'SCRIPT'\nliteral docs\nDOC\npytest -q\nSCRIPT", (1, 0, 0)),
        ("sh <<'SCRIPT'\ncat <<'DOC'\npytest -q\nDOC\ngit diff --stat\nSCRIPT", (0, 1, 0)),
        ("cat <<'DOC'\npytest -q\n", (1, 0, 0)),
        ("bash -lc 'pytest -q'", (1, 0, 0)),
        ("sh -c 'git diff'", (0, 1, 0)),
        ('/bin/sh -c "rg foo"', (0, 0, 1)),
        ("sh -c 'pwd' 'example git diff now'", (0, 0, 0)),
        ("rg -n pytest tests", (0, 0, 1)),
        ("grep -R git diff", (0, 0, 1)),
        ("python -m pytest -k rg", (1, 0, 0)),
        (".venv/bin/pytest -k grep", (1, 0, 0)),
        ("git -C src diff -- pytest rg", (0, 1, 0)),
        ("bash -lc 'rg pytest && git diff --stat'", (0, 1, 1)),
        ("rg pytest | pytest -q", (1, 0, 1)),
        ("rg $(git diff --name-only) pytest", (0, 1, 1)),
        ("rtk pytest -q && grep needle", (1, 0, 1)),
        ('grep -n "run pytest here" tutorial.md', (0, 0, 1)),
        ("bash -lc 'git diff && pytest -q' && echo done", (1, 1, 0)),
        ('sh -c "echo try pytest now" && git diff', (0, 1, 0)),
        ("cat 'try rg here' && sh -c 'pytest' 'git diff'", (1, 0, 0)),
        ("sh -c 'git diff|cat' || printf \"try grep next\"", (0, 1, 0)),
        ("python -m pytest -q && bash -lc 'git diff --stat'", (1, 1, 0)),
        ("echo 'partial", (0, 0, 0)),
        ("pwd # pytest -q && git diff && rg TODO", (0, 0, 0)),
        ('echo "run pytest here" "$(pwd)"', (0, 0, 0)),
        ('printf "use git diff now" "$(date)"', (0, 0, 0)),
        ('echo "$(date) try rg here"', (0, 0, 0)),
        ('echo "$(printf \'run pytest here\')"', (0, 0, 0)),
        ('echo "`git diff`"', (0, 1, 0)),
        ('echo "run pytest here" `rg file`', (0, 0, 1)),
        ('echo "$(git diff) try pytest now" && grep foo', (0, 1, 1)),
        ("echo '$(pytest)' '`git diff`' $(pwd)", (0, 0, 0)),
        (r'echo "\$(pytest)" "\`git diff\`"', (0, 0, 0)),
        ('echo "$(echo $(git diff))"', (0, 1, 0)),
        ('echo $(printf "run pytest here") && git diff', (0, 1, 0)),
        ("echo $(sh -c 'rg file')", (0, 0, 1)),
        ("# $(pytest) && git diff\nrg TODO", (0, 0, 1)),
        ("pwd;# don't run pytest\ngit diff", (0, 1, 0)),
        ("bash -lc 'pwd # git diff\npytest -q'", (1, 0, 0)),
        ("echo '#'; git diff # rg TODO", (0, 1, 0)),
        (r"echo \# && pytest", (1, 0, 0)),
        ("echo file#part && git diff", (0, 1, 0)),
        ("echo $(date); bash -lc 'cd src && pytest -q # git diff'", (1, 0, 0)),
        ("echo ${name#prefix} && rg needle", (0, 0, 1)),
        ("echo ${name:- #missing} && git diff", (0, 1, 0)),
        ("pwd \\\n# pytest && git diff && rg TODO", (0, 0, 0)),
        ("bash -lc 'pwd # $(date) && git diff && rg TODO'", (0, 0, 0)),
        ('echo "$(git diff)" # pytest', (0, 1, 0)),
    ],
)
def test_exec_metrics_exclude_printed_examples(tmp_path: Path, command: str, expected: tuple[int, ...]) -> None:
    from swe_runner.trace_extraction.openclaw_jsonl import reconstruct_openclaw_jsonl_session

    path = tmp_path / "case.jsonl"
    call = {"type": "toolCall", "name": "exec", "arguments": {"command": command}}
    message = {"role": "assistant", "content": [call], "usage": {"input": 1}}
    path.write_text(json.dumps({"type": "message", "message": message}), encoding="utf-8")
    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["exec_command_count"] == 1
    assert (trace["pytest_command_count"], trace["git_diff_command_count"], trace["search_command_count"]) == expected


_DEEP_ARGUMENT_DEPTH = max(10000, sys.getrecursionlimit() * 2 + 100)


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"command": "rtk pytest -q && git diff && rg TODO"}, (2, 1, 1, 1)),
        ('{"command":"rtk pytest -q && git diff && rg TODO"}', (2, 1, 1, 1)),
        (' \ufeff{"cmd":"git diff"}', (2, 0, 1, 0)),
        ('{"command":"pytest","cmd":"rg TODO"}', (2, 1, 0, 0)),
        ('{"command":" ","cmd":"grep needle"}', (2, 0, 0, 1)),
        ('{"command":"pytest","command":"git diff"}', (1, 0, 0, 0)),
        ('{"command":"pytest"', (1, 0, 0, 0)),
        ('["pytest"]', (1, 0, 0, 0)),
        ('{"command":false}', (1, 0, 0, 0)),
        ('{"command":"pytest","extra":NaN}', (1, 0, 0, 0)),
        (json.dumps('{"command":"pytest"}'), (1, 0, 0, 0)),
        (
            '{"command":"pytest","extra":' + "[" * _DEEP_ARGUMENT_DEPTH + "]" * _DEEP_ARGUMENT_DEPTH + "}",
            (1, 0, 0, 0),
        ),
    ],
    ids=[
        "object", "serialized", "bom", "priority", "fallback", "duplicate",
        "broken", "array", "flag", "nonfinite", "twice", "deep",
    ],
)
def test_exec_argument_encoding_preserves_trace(
    tmp_path: Path, arguments: object, expected: tuple[int, ...]
) -> None:
    from swe_runner.trace_extraction.openclaw_jsonl import reconstruct_openclaw_jsonl_session

    calls = [
        {"type": "toolCall", "name": "exec", "arguments": arguments},
        {"type": "toolCall", "name": "read", "arguments": '{"command":"pytest"}'},
        {"type": "toolCall", "name": "exec", "arguments": {"command": "pwd"}},
    ]
    message = {"role": "assistant", "content": calls, "usage": {"input": 7}}
    path = tmp_path / "session.jsonl"
    path.write_text(json.dumps({"type": "message", "message": message}), encoding="utf-8")

    trace = reconstruct_openclaw_jsonl_session(path)
    assert trace is not None
    assert trace["steps"][0]["assistant_output"][0]["arguments"] == arguments
    assert trace["tool_call_counts"] == {"exec": 2, "read": 1}
    assert trace["total_input_tokens"] == 7
    assert (
        trace["exec_command_count"],
        trace["pytest_command_count"],
        trace["git_diff_command_count"],
        trace["search_command_count"],
    ) == expected

@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("command -V pytest && which rg && type git diff", (0, 0, 0)),
        ("command -v pytest && rg TODO", (0, 0, 1)),
        ("command -p -v pytest && type -a git diff", (0, 0, 0)),
        ("env -S 'A=1' sh -c 'pytest' rg", (1, 0, 0)),
        ("env -S git diff", (0, 1, 0)),
        ("env --split-string grep README.md README.md", (0, 0, 1)),
        ("env -u pytest /usr/bin/true", (0, 0, 0)),
        ("env -u rg /usr/bin/git diff -- README.md", (0, 1, 0)),
        ("env -u pytest /usr/bin/grep pytest README.md", (0, 0, 1)),
        ("env PYTHONPATH=. .venv/bin/pytest -k rg", (1, 0, 0)),
        ("docker exec -w '/my repo' pytest env LC_ALL=C /bin/grep pytest tests", (0, 0, 1)),
        ("conda run -n rg git -C 'some path' diff -- pytest", (0, 1, 0)),
        ("env -u pytest echo rg", (0, 0, 0)),
        ("env -u pytest", (0, 0, 0)),
        ("env -u pytest cat 'git diff' | rg TODO", (0, 0, 1)),
        ("env FOO=1 tokenless rtk git diff", (0, 1, 0)),
        ("command pytest -q", (1, 0, 0)),
        ("command -p pytest -q", (1, 0, 0)),
        ("which pytest && pytest -q", (1, 0, 0)),
        ("type git diff && git diff --stat", (0, 1, 0)),
    ],
)
@pytest.mark.parametrize("include_steps", [True, False])
def test_command_lookups_are_not_tool_invocations(
    tmp_path: Path, command: str, expected: tuple[int, ...], include_steps: bool
) -> None:
    from swe_runner.trace_extraction.openclaw_jsonl import reconstruct_openclaw_jsonl_session

    path = tmp_path / "lookup.jsonl"
    call = {"type": "toolCall", "name": "exec", "arguments": {"command": command}}
    message = {"role": "assistant", "content": [call], "usage": {"input": 2}}
    path.write_text(json.dumps({"type": "message", "message": message}) + "\n", encoding="utf-8")
    trace = reconstruct_openclaw_jsonl_session(path, include_steps=include_steps)
    assert trace is not None
    assert trace["exec_command_count"] == 1
    assert (
        trace["pytest_command_count"],
        trace["git_diff_command_count"],
        trace["search_command_count"],
    ) == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("docker exec -w /repo c bash -c 'pytest -q'", "pytest -q"),
        (
            "docker exec -it -u root -e PYTHONPATH=. --workdir=/repo -- c /bin/bash -lc 'git diff'",
            "git diff",
        ),
        ('docker exec -w "/my work/dir" -e "FOO=a b" c bash -c \'pytest -q\'', "pytest -q"),
        ("timeout 120 bash -lc 'pytest -q'", "pytest -q"),
        ("timeout --signal=KILL -k 5s --foreground 60 sh -c 'grep -rn needle src/'", "grep -rn needle src/"),
        ("PYTHONPATH=. FOO=bar bash -c 'pytest -q'", "pytest -q"),
        ("env -i -u FOO --chdir /tmp BAR=1 sh -c 'git diff --stat'", "git diff --stat"),
        ("env -iu FOO -- BAR=1 dash -ec 'rg TODO'", "rg TODO"),
        ("conda run -n testbed bash -c 'pytest -q'", "pytest -q"),
        (
            "conda run --no-capture-output --live-stream --cwd /repo -p /opt/env -- zsh -ceu 'pytest'",
            "pytest",
        ),
        ("nohup -- bash -c 'pytest -q'", "pytest -q"),
        ("nice -n 10 bash -c 'pytest -q'", "pytest -q"),
        ("nice --adjustment=5 ksh -c 'git diff'", "git diff"),
        ("stdbuf -oL -eL bash -c 'rg needle'", "rg needle"),
        ("sudo -n -H -u root -E FOO=1 bash -c 'pytest -q'", "pytest -q"),
        ("command -p bash -c 'pytest -q'", "pytest -q"),
        ("bash -o errexit -c 'pytest -q'", "pytest -q"),
        ("bash +o pipefail --login --norc --noprofile --rcfile /tmp/rc -c 'pytest -q'", "pytest -q"),
        ("bash --init-file=/tmp/init -c -- 'pytest -q'", "pytest -q"),
        ("env FOO=1 bash -c 'pwd' pytest", "pwd"),
        ("bash -c '' pytest", ""),
        ("command -v bash -c 'pytest'", None),
        ("command -p -V bash -c 'pytest'", None),
        ("env FOO=1 command -v bash -c 'pytest'", None),
        ("bash -- -c 'pytest'", None),
        ("bash +c 'pytest'", None),
        ("bash -c", None),
        ("docker exec --help c bash -c 'pytest'", None),
        ("bash -c 'unterminated", None),
        ("echo \"docker exec -w /repo c bash -c 'pytest'\"", None),
    ],
)
def test_unwrap_shell_script_handles_wrappers_and_options(command: str, expected: str | None) -> None:
    from swe_runner.trace_extraction.openclaw_jsonl import _unwrap_command

    assert _unwrap_command(command)[1] == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("docker exec -w /repo c bash -c 'pytest -q'", (1, 0, 0)),
        (
            "docker exec -w /repo c bash -lc "
            "'source /opt/miniconda3/etc/profile.d/conda.sh && conda activate testbed "
            "&& python -m pytest tests/test_a.py -x -v'",
            (1, 0, 0),
        ),
        ("docker exec -w /repo c bash -c 'git diff'", (0, 1, 0)),
        ("docker exec -w /repo c bash -c 'rg TODO src/'", (0, 0, 1)),
        (
            'docker exec -it -u root -e PYTHONPATH=. -w "/my work" c '
            "/bin/bash -lc 'pytest -q && git diff --stat && grep -rn needle src/'",
            (1, 1, 1),
        ),
        ("timeout 120 bash -lc 'pytest -q'", (1, 0, 0)),
        ("timeout --signal=KILL 60 sh -c 'grep -rn needle src/'", (0, 0, 1)),
        ("PYTHONPATH=. bash -c 'pytest -q'", (1, 0, 0)),
        ("env -u FOO BAR=1 sh -c 'git diff --stat'", (0, 1, 0)),
        ("conda run -n testbed bash -c 'pytest -q'", (1, 0, 0)),
        ("conda run --no-capture-output --prefix /opt/conda/envs/testbed -- bash -c 'git diff'", (0, 1, 0)),
        ("nohup nice -n 5 stdbuf -oL -eL bash -c 'rg TODO src/'", (0, 0, 1)),
        ("sudo -u root -E FOO=1 bash -c 'pytest -q'", (1, 0, 0)),
        ("command -p bash -c 'git diff'", (0, 1, 0)),
        ("bash -o errexit -c 'pytest -q'", (1, 0, 0)),
        ("bash --login --norc --noprofile --rcfile /tmp/rc +o pipefail -c 'rg needle src/'", (0, 0, 1)),
        ("docker exec -w /repo c bash -c \"timeout 60 sh -c 'pytest -q'\"", (1, 0, 0)),
        ("docker exec -w /repo c bash -c 'pwd # pytest -q\ngit diff'", (0, 1, 0)),
        ("bash -c 'cat >README.md <<\"DOC\"\npytest -q\ngit diff\nrg TODO\nDOC'", (0, 0, 0)),
        ("docker exec c bash -lc 'cat <<\"END\"\npytest\nrg TODO\nEND\ngit diff'", (0, 1, 0)),
        ('sh -c \'pwd\ncat <<"END"\npytest\nEND\ngit diff\ncat <<"END"\nrg TODO\nEND\'', (0, 1, 0)),
        ("bash -c 'sh <<\"END\"\npytest\nEND'", (1, 0, 0)),
        ("bash -c 'cat <<\"END\" | /bin/sh -x\nrg TODO\nEND'", (0, 0, 1)),
        ("bash -c 'cat <<\"END\" | tee README.md\npytest\nEND'", (0, 0, 0)),
        ("bash -c 'cat <<END\n$(rg TODO)\nEND'", (0, 0, 1)),
        ("bash -c 'cat <<\"END\"\npytest'", (1, 0, 0)),
        ("echo \"docker exec -w /repo c bash -c 'pytest'\"", (0, 0, 0)),
        ("timeout 60 bash -c 'echo pytest && printf \"git diff\"'", (0, 0, 0)),
        ("timeout 60 bash -c 'which rg'", (0, 0, 0)),
        ("env FOO=1 bash -c 'pwd' pytest", (0, 0, 0)),
        ("docker exec -w /repo c bash -c 'pwd' pytest", (0, 0, 0)),
        ("command -v bash -c 'pytest'", (0, 0, 0)),
        ("env FOO=1 command -v bash -c 'pytest'", (0, 0, 0)),
        ("docker exec -w /repo c bash -c 'cd /repo && pytest -q", (1, 0, 0)),
        ("bash -c 'bash -c \"bash -c \\\"bash -c pytest\\\"\"'", (1, 0, 0)),
        (
            "bash -c 'bash -c \"bash -c \\\"bash -c \\\\\\\"bash -c pytest\\\\\\\"\\\"\"'",
            (0, 0, 0),
        ),
    ],
)
@pytest.mark.parametrize("include_steps", [True, False])
def test_wrapped_shell_commands_in_trace_metrics(
    tmp_path: Path, command: str, expected: tuple[int, int, int], include_steps: bool
) -> None:
    from swe_runner.trace_extraction.openclaw_jsonl import (
        _is_git_diff_command,
        _is_pytest_command,
        _is_search_command,
        reconstruct_openclaw_jsonl_session,
    )

    assert (
        int(_is_pytest_command(command)),
        int(_is_git_diff_command(command)),
        int(_is_search_command(command)),
    ) == expected

    path = tmp_path / "wrapped.jsonl"
    call = {"type": "toolCall", "name": "exec", "arguments": {"command": command}}
    message = {"role": "assistant", "content": [call], "usage": {"input": 3}}
    path.write_text(json.dumps({"type": "message", "message": message}) + "\n", encoding="utf-8")
    trace = reconstruct_openclaw_jsonl_session(path, include_steps=include_steps)
    assert trace is not None
    assert trace["exec_command_count"] == 1
    assert (
        trace["pytest_command_count"],
        trace["git_diff_command_count"],
        trace["search_command_count"],
    ) == expected


def test_record_and_analyze_wrapped_docker_exec_trace_metrics(tmp_path: Path) -> None:
    profiles_root = tmp_path / "openclaw-profiles"
    sessions_dir = profiles_root / "django__django-12345" / "agents" / "django__django-12345" / "sessions"
    sessions_dir.mkdir(parents=True)
    session_file = sessions_dir / "session-wrapped.jsonl"
    commands = [
        "docker exec -w /testbed swe-c1 bash -c 'rg TODO src/'",
        (
            "docker exec -w /testbed swe-c1 bash -lc "
            "'source /opt/miniconda3/etc/profile.d/conda.sh && conda activate testbed "
            "&& python -m pytest tests/test_a.py -x -v'"
        ),
        "docker exec -w /testbed swe-c1 bash -c 'git diff --stat'",
        "docker exec -w /testbed swe-c1 bash -c 'echo pytest && which rg'",
    ]
    events = [
        {"type": "session", "id": "session-wrapped", "timestamp": "2026-04-24T00:00:00+00:00"},
        {
            "type": "message",
            "id": "user-1",
            "timestamp": "2026-04-24T00:00:01+00:00",
            "message": {"role": "user", "content": [{"type": "text", "text": "Issue ID: django__django-12345\n"}]},
        },
        {
            "type": "message",
            "id": "assistant-1",
            "timestamp": "2026-04-24T00:00:02+00:00",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "toolCall", "id": f"tc-{idx}", "name": "exec", "arguments": {"command": cmd}}
                    for idx, cmd in enumerate(commands, start=1)
                ],
                "usage": {"input": 40, "output": 10},
                "model": "gpt-5.2",
                "provider": "openai",
            },
        },
    ]
    session_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    trace_root = tmp_path / "traces"
    recorded = record_openclaw_jsonl_traces_in_window(
        parse_time_value("2026-04-24T00:00:00+00:00"),
        parse_time_value("2026-04-24T00:00:10+00:00"),
        profiles_root=profiles_root,
        trace_root=trace_root,
    )
    assert len(recorded) == 1
    data = json.loads(recorded[0].read_text(encoding="utf-8"))
    assert data["exec_command_count"] == 4
    assert data["pytest_command_count"] == 1
    assert data["git_diff_command_count"] == 1
    assert data["search_command_count"] == 1

    per_trace_rows, _ = analyze_trace_files(trace_root, include_metrics=True)
    assert len(per_trace_rows) == 1
    assert per_trace_rows[0]["exec_command_count"] == 4
    assert per_trace_rows[0]["pytest_command_count"] == 1
    assert per_trace_rows[0]["git_diff_command_count"] == 1
    assert per_trace_rows[0]["search_command_count"] == 1
