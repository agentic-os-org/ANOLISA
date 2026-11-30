"""Tests for the session-report module."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from agent_sec_cli.observability.session_report import (
    SessionReport,
    _parse_metrics,
    build_session_report,
    format_text,
)
from agent_sec_cli.security_events.schema import SecurityEvent
from agent_sec_cli.security_events.sqlite_reader import SqliteEventReader
from agent_sec_cli.security_events.sqlite_writer import SqliteEventWriter


def _fake_session(sid="sess-1", first=1000.0, last=1060.0, turns=3, events=9):
    s = MagicMock()
    s.session_id = sid
    s.first_seen_epoch = first
    s.last_seen_epoch = last
    s.turn_count = turns
    s.event_count = events
    return s


def _fake_run(rid="run-1", start=1000.0, end=1020.0, preview="hello", events=3):
    r = MagicMock()
    r.run_id = rid
    r.started_at_epoch = start
    r.ended_at_epoch = end
    r.user_input_preview = preview
    r.event_count = events
    return r


def _fake_event(hook, metrics=None, raw_metrics_json=None):
    e = MagicMock()
    e.hook = hook
    e.metrics_json = (
        raw_metrics_json if raw_metrics_json is not None else json.dumps(metrics or {})
    )
    return e


class TestParseMetrics:
    def test_object_payload_passes_through(self):
        assert _parse_metrics('{"request_payload_bytes": 5}') == {
            "request_payload_bytes": 5
        }

    @pytest.mark.parametrize("raw", ["null", "[1, 2]", "42", '"metrics"', "true"])
    def test_non_object_payload_returns_empty_dict(self, raw):
        assert _parse_metrics(raw) == {}

    def test_missing_or_invalid_payload_returns_empty_dict(self):
        assert _parse_metrics(None) == {}
        assert _parse_metrics("") == {}
        assert _parse_metrics("{not json") == {}


class TestBuildSessionReport:
    def test_unknown_session_returns_none(self):
        reader = MagicMock()
        reader.list_sessions.return_value = []
        rpt = build_session_report("nonexistent", reader)
        assert rpt is None

    def test_basic_session(self):
        reader = MagicMock()
        reader.list_sessions.return_value = [_fake_session()]
        reader.list_runs.return_value = [_fake_run()]
        reader.list_events.return_value = [
            _fake_event(
                "after_llm_call",
                {"request_payload_bytes": 1000, "response_stream_bytes": 200},
            ),
            _fake_event("before_tool_call", {"tool_name": "run_shell_command"}),
            _fake_event("before_tool_call", {"tool_name": "run_shell_command"}),
            _fake_event("before_tool_call", {"tool_name": "read_file"}),
        ]
        rpt = build_session_report("sess-1", reader)
        assert rpt.llm_calls == 1
        assert rpt.request_bytes == 1000
        assert rpt.response_bytes == 200
        assert rpt.tool_breakdown == {"run_shell_command": 2, "read_file": 1}
        assert rpt.turn_count == 3
        assert rpt.security_hint == "security-events DB not found"

    def test_non_object_metrics_are_skipped(self):
        reader = MagicMock()
        reader.list_sessions.return_value = [_fake_session()]
        reader.list_runs.return_value = [_fake_run()]
        reader.list_events.return_value = [
            _fake_event("after_llm_call", raw_metrics_json="null"),
            _fake_event("after_llm_call", raw_metrics_json="[1, 2]"),
            _fake_event("before_tool_call", raw_metrics_json="42"),
            _fake_event("before_tool_call", raw_metrics_json='"tool"'),
        ]
        rpt = build_session_report("sess-1", reader)
        assert rpt.llm_calls == 2
        assert rpt.request_bytes == 0
        assert rpt.response_bytes == 0
        assert rpt.tool_breakdown == {"unknown": 2}

    def test_security_verdicts(self):
        reader = MagicMock()
        reader.list_sessions.return_value = [_fake_session()]
        reader.list_runs.return_value = [_fake_run()]
        reader.list_events.return_value = []

        sec_reader = MagicMock()
        sec_reader.count_by_category_and_result.return_value = {
            "code_scan": {"failed": 1, "succeeded": 2},
            "prompt_scan": {"succeeded": 1},
        }
        rpt = build_session_report("sess-1", reader, sec_reader)
        assert rpt.security_verdicts["code_scan"] == {
            "succeeded": 2,
            "failed": 1,
        }
        assert rpt.security_verdicts["prompt_scan"] == {"succeeded": 1}
        assert rpt.security_hint == ""

    def test_security_empty_returns_hint(self):
        reader = MagicMock()
        reader.list_sessions.return_value = [_fake_session()]
        reader.list_runs.return_value = [_fake_run()]
        reader.list_events.return_value = []

        sec_reader = MagicMock()
        sec_reader.count_by_category_and_result.return_value = {}
        rpt = build_session_report("sess-1", reader, sec_reader)
        assert rpt.security_verdicts == {}
        assert "session_id" in rpt.security_hint

    def test_security_query_failure_returns_hint(self):
        reader = MagicMock()
        reader.list_sessions.return_value = [_fake_session()]
        reader.list_runs.return_value = [_fake_run()]
        reader.list_events.return_value = []

        sec_reader = MagicMock()
        sec_reader.count_by_category_and_result.return_value = None
        rpt = build_session_report("sess-1", reader, sec_reader)
        assert rpt.security_verdicts == {}
        assert rpt.security_hint == "failed to query security events"

    def test_security_query_exception_returns_hint(self):
        reader = MagicMock()
        reader.list_sessions.return_value = [_fake_session()]
        reader.list_runs.return_value = [_fake_run()]
        reader.list_events.return_value = []

        sec_reader = MagicMock()
        sec_reader.count_by_category_and_result.side_effect = RuntimeError("db locked")
        rpt = build_session_report("sess-1", reader, sec_reader)
        assert rpt.security_verdicts == {}
        assert rpt.security_hint == "failed to query security events"


class TestSessionReportAggregation:
    """Regression coverage for session-wide security totals in real SQLite."""

    def test_counts_security_events_beyond_candidate_cap(self, tmp_path: Path) -> None:
        db_path = str(tmp_path / "security-events.db")
        writer = SqliteEventWriter(path=db_path, max_age_days=None)
        try:
            for _ in range(1000):
                writer.write(
                    SecurityEvent(
                        event_type="code_scan",
                        category="code_scan",
                        result="succeeded",
                        session_id="sess-big",
                        details={},
                    )
                )
            writer.write(
                SecurityEvent(
                    event_type="code_scan",
                    category="code_scan",
                    result="failed",
                    session_id="sess-big",
                    details={},
                )
            )
            writer.write(
                SecurityEvent(
                    event_type="code_scan",
                    category="code_scan",
                    result="failed",
                    session_id="other-session",
                    details={},
                )
            )
        finally:
            writer.close()

        obs_reader = MagicMock()
        obs_reader.list_sessions.return_value = [_fake_session(sid="sess-big")]
        obs_reader.list_runs.return_value = [_fake_run()]
        obs_reader.list_events.return_value = []

        sec_reader = SqliteEventReader(path=db_path)
        try:
            rpt = build_session_report("sess-big", obs_reader, sec_reader)
        finally:
            sec_reader.close()

        assert rpt is not None
        assert rpt.security_verdicts == {"code_scan": {"failed": 1, "succeeded": 1000}}
        assert rpt.security_hint == ""


class TestFormatText:
    def test_basic_format(self):
        rpt = SessionReport(
            session_id="abc123def456",
            first_seen="2026-06-03 14:30:00",
            last_seen="2026-06-03 15:02:00",
            duration_seconds=1920,
            turn_count=8,
            llm_calls=23,
            request_bytes=1200000,
            response_bytes=340000,
            tool_breakdown={
                "run_shell_command": 18,
                "read_file": 12,
                "skill": 2,
            },
            security_verdicts={
                "code_scan": {"succeeded": 15},
                "prompt_scan": {"succeeded": 23},
            },
        )
        text = format_text(rpt)
        assert "abc123def456" in text
        assert "8 turns" in text
        assert "23" in text
        assert "run_shell_command(18)" in text
        assert "code_scan" in text

    def test_hint_in_format(self):
        rpt = SessionReport(
            session_id="x",
            first_seen="",
            last_seen="",
            duration_seconds=0,
            turn_count=0,
            llm_calls=0,
            request_bytes=0,
            response_bytes=0,
            security_hint="hooks may not pass session_id",
        )
        text = format_text(rpt)
        assert "hooks may not pass session_id" in text

    def test_no_tools(self):
        rpt = SessionReport(
            session_id="x",
            first_seen="",
            last_seen="",
            duration_seconds=0,
            turn_count=0,
            llm_calls=0,
            request_bytes=0,
            response_bytes=0,
        )
        text = format_text(rpt)
        assert "(none)" in text


class TestToDict:
    def test_json_roundtrip(self):
        rpt = SessionReport(
            session_id="test",
            first_seen="2026-06-03 14:30:00",
            last_seen="2026-06-03 15:00:00",
            duration_seconds=1800,
            turn_count=5,
            llm_calls=10,
            request_bytes=50000,
            response_bytes=5000,
            tool_breakdown={"bash": 3},
            security_verdicts={"code_scan": {"succeeded": 5}},
        )
        d = rpt.to_dict()
        serialized = json.dumps(d)
        parsed = json.loads(serialized)
        assert parsed["session_id"] == "test"
        assert parsed["turn_count"] == 5
        assert parsed["security_hint"] is None
