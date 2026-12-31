"""Regression tests for null tools and tool_endpoints in session_trace_converter."""

from __future__ import annotations

import json
from pathlib import Path

from ce_runner.session_trace_converter import convert_session_to_trace


def test_convert_session_to_trace_allows_null_tools_and_endpoints(tmp_path: Path) -> None:
    session_path = tmp_path / "session.jsonl"
    session_path.write_text(
        json.dumps(
            {
                "type": "session",
                "id": "sess-null-tools",
                "timestamp": "2026-12-30T00:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    trace_path = tmp_path / "trace.jsonl"
    task = {
        "task_id": "T-NULL-TOOLS",
        "tools": None,
        "tool_endpoints": None,
    }

    result = convert_session_to_trace(str(session_path), task, str(trace_path))

    assert trace_path.is_file()
    assert isinstance(result, dict)
