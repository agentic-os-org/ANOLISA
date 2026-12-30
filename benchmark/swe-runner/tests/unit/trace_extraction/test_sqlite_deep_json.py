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

"""Regression tests for deeply nested OpenClaw SQLite event JSON."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

from swe_runner.trace_extraction import openclaw_sqlite
from swe_runner.trace_extraction.openclaw_sqlite import build_usage_report, read_store_usage

DEEP_DEPTH = max(10000, sys.getrecursionlimit() * 2 + 100)


def _deep_event() -> str:
    return "[" * DEEP_DEPTH + "]" * DEEP_DEPTH


def _turn_event(input_tokens: int, output_tokens: int = 2, cache_read: int = 3) -> str:
    usage = {"input": input_tokens, "output": output_tokens, "cacheRead": cache_read}
    return json.dumps({"message": {"role": "assistant", "usage": usage}})


def _aggregate_event(input_tokens: int, output_tokens: int = 2, cache_read: int = 3) -> str:
    usage = {"input": input_tokens, "output": output_tokens, "cacheRead": cache_read}
    usage["total"] = input_tokens + output_tokens + cache_read
    return json.dumps({"type": "model.completed", "data": {"usage": usage}})


def _create_store(
    store_path: Path,
    *,
    turns: list[tuple[str, int, str]],
    aggregates: list[str] | None = None,
) -> Path:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(store_path)
    with connection:
        connection.execute(
            "CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT, created_at TEXT)"
        )
        connection.execute("CREATE TABLE trajectory_runtime_events (event_json TEXT)")
        connection.executemany(
            "INSERT INTO transcript_events VALUES (?, ?, ?, ?)",
            [(session, seq, event, "2026-12-25T00:00:00Z") for session, seq, event in turns],
        )
        connection.executemany(
            "INSERT INTO trajectory_runtime_events VALUES (?)",
            [(event,) for event in aggregates or []],
        )
    connection.close()
    return store_path


def test_deep_transcript_row_is_skipped_and_valid_turn_is_counted(tmp_path: Path) -> None:
    store = _create_store(
        tmp_path / "openclaw-agent.sqlite",
        turns=[
            ("session-1", 1, _deep_event()),
            ("session-1", 2, _turn_event(10)),
        ],
        aggregates=[_aggregate_event(10)],
    )

    usage = read_store_usage(store)

    for value, expected in ((usage.requests, 1), (usage.input_tokens, 10), (usage.prompt_tokens, 13)):
        assert value == expected
    assert usage.aggregate_agrees is True


def test_deep_aggregate_row_is_skipped_and_valid_aggregate_corroborates(tmp_path: Path) -> None:
    store = _create_store(
        tmp_path / "openclaw-agent.sqlite",
        turns=[("session-1", 1, _turn_event(10))],
        aggregates=[_deep_event(), _aggregate_event(10)],
    )

    usage = read_store_usage(store)

    assert usage.requests == 1
    assert usage.reported is not None
    if usage.reported["input"] != 10:
        raise AssertionError(usage.reported)
    assert usage.aggregate_agrees is True


def test_deep_only_store_reports_no_turns_instead_of_crashing(tmp_path: Path) -> None:
    store = _create_store(
        tmp_path / "openclaw-agent.sqlite",
        turns=[("session-1", 1, _deep_event())],
        aggregates=[_deep_event()],
    )

    usage = read_store_usage(store)

    for value in (usage.requests, usage.prompt_tokens):
        assert value == 0
    assert usage.reported is None
    assert usage.aggregate_agrees is None


def test_recursion_error_from_json_decoder_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _create_store(
        tmp_path / "openclaw-agent.sqlite",
        turns=[("session-1", 1, _turn_event(10))],
        aggregates=[_aggregate_event(10)],
    )

    def fail_load(*args: object, **kwargs: object) -> object:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(openclaw_sqlite.json, "loads", fail_load)
    usage = read_store_usage(store)

    assert usage.requests == 0
    assert usage.reported is None


def test_load_event_json_returns_none_for_unusable_rows() -> None:
    for raw in (_deep_event(), "[]", "not json", None):
        assert openclaw_sqlite._load_event_json(raw) is None
    assert openclaw_sqlite._load_event_json(_turn_event(10)) is not None


def test_build_usage_report_keeps_valid_profile_beside_deep_profile(tmp_path: Path) -> None:
    deep_store = _create_store(
        tmp_path / "deep" / "agents" / "deep" / "agent" / "openclaw-agent.sqlite",
        turns=[("deep-session", 1, _deep_event())],
        aggregates=[_deep_event()],
    )
    valid_store = _create_store(
        tmp_path / "valid" / "agents" / "valid" / "agent" / "openclaw-agent.sqlite",
        turns=[("valid-session", 1, _turn_event(20))],
        aggregates=[_aggregate_event(20)],
    )
    assert deep_store.is_file() and valid_store.is_file()

    report = build_usage_report(arm="a", profiles_root=tmp_path)

    for key, expected in (("instances", 2), ("requests", 1), ("prompt_tokens", 23)):
        assert report["totals"][key] == expected
    assert report["instances"]["deep"]["requests"] == 0
    assert report["instances"]["valid"]["requests"] == 1
