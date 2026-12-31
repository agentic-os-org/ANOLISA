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

"""Tests for token accounting read from OpenClaw's SQLite transcript store.

The fixtures reproduce the schema observed in an OpenClaw 2026.8.2 run: per-turn
usage under ``transcript_events.event_json.message.usage``, and a session
aggregate under ``trajectory_runtime_events.event_json.data.usage`` where the sum
is spelled ``total`` rather than ``totalTokens``.
"""

import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from swe_runner.trace_extraction import openclaw_sqlite
from swe_runner.trace_extraction.openclaw_sqlite import (
    SqliteUsageError,
    build_usage_report,
    find_agent_stores,
    read_profiles_usage,
    read_store_usage,
)


def _turn_event(*, input_tokens: int, output_tokens: int, cache_read: int, cache_write: int = 0) -> str:
    return json.dumps(
        {
            "message": {
                "role": "assistant",
                "model": "qwen3-coder-plus",
                "usage": {
                    "input": input_tokens,
                    "output": output_tokens,
                    "cacheRead": cache_read,
                    "cacheWrite": cache_write,
                    "totalTokens": input_tokens + output_tokens + cache_read + cache_write,
                },
            }
        }
    )


def _write_store(
    store_path: Path,
    *,
    turns: list[dict[str, int]],
    aggregate: dict[str, int] | None,
    session_id: str = "session-1",
) -> Path:
    store_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(store_path)
    with connection:
        connection.execute(
            "CREATE TABLE transcript_events (session_id TEXT, seq INTEGER, event_json TEXT, created_at TEXT)"
        )
        connection.execute("CREATE TABLE trajectory_runtime_events (event_json TEXT)")
        for seq, turn in enumerate(turns, start=1):
            connection.execute(
                "INSERT INTO transcript_events VALUES (?, ?, ?, ?)",
                (
                    session_id,
                    seq,
                    _turn_event(
                        input_tokens=turn["input"],
                        output_tokens=turn["output"],
                        cache_read=turn["cacheRead"],
                        cache_write=turn.get("cacheWrite", 0),
                    ),
                    "2026-07-28T00:00:00Z",
                ),
            )
        # A user message carries no usage record and must not count as a request.
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, ?)",
            (session_id, 0, json.dumps({"message": {"role": "user", "content": "fix it"}}), "2026-07-28T00:00:00Z"),
        )
        if aggregate is not None:
            connection.execute(
                "INSERT INTO trajectory_runtime_events VALUES (?)",
                (json.dumps({"type": "model.completed", "data": {"usage": aggregate}}),),
            )
    connection.close()
    return store_path


def _profile_store(profiles_root: Path, instance_id: str) -> Path:
    return profiles_root / instance_id / "agents" / instance_id / "agent" / "openclaw-agent.sqlite"


@pytest.mark.parametrize("aggregate", [False, True])
@pytest.mark.parametrize(
    ("fields", "key"),
    [
        (r'"usage":{"input":900,"\u0069nput":12,"output":3,"cacheRead":0}', "input"),
        ('"usage":{},"usage":{"input":12,"output":3,"cacheRead":0}', "usage"),
    ],
)
def test_ambiguous_usage_cannot_corroborate_billing(tmp_path: Path, aggregate: bool, fields: str, key: str) -> None:
    counters = {"input": 12, "output": 3, "cacheRead": 0}
    store = _write_store(tmp_path / "agent.sqlite", turns=[counters], aggregate=counters)
    with closing(sqlite3.connect(store)) as connection, connection:
        if aggregate:
            event = '{"type":"model.completed","data":{' + fields + "}}"
            connection.execute("UPDATE trajectory_runtime_events SET event_json = ?", (event,))
        else:
            event = '{"message":{"role":"assistant",' + fields + "}}"
            connection.execute("UPDATE transcript_events SET event_json = ? WHERE seq = 1", (event,))

    with pytest.raises(SqliteUsageError, match="duplicate") as error:
        read_store_usage(store)
    assert str(store) in str(error.value)
    assert repr(key) in str(error.value)


@pytest.mark.parametrize("as_blob", [False, True])
@pytest.mark.parametrize("aggregate", [False, True])
def test_bom_prefixed_usage_matches_across_sqlite_storage_classes(
    tmp_path: Path, as_blob: bool, aggregate: bool
) -> None:
    counters = {"input": 12, "output": 3, "cacheRead": 2}
    store = _write_store(tmp_path / "agent.sqlite", turns=[counters], aggregate=counters)
    with closing(sqlite3.connect(store)) as connection, connection:
        if aggregate:
            raw = json.dumps({"type": "model.completed", "data": {"usage": counters}})
            query = "UPDATE trajectory_runtime_events SET event_json = ?"
        else:
            raw = _turn_event(input_tokens=12, output_tokens=3, cache_read=2)
            query = "UPDATE transcript_events SET event_json = ? WHERE seq = 1"
        prefixed = "\ufeff" + raw
        connection.execute(query, (prefixed.encode() if as_blob else prefixed,))

    usage = read_store_usage(store)
    assert usage.requests == 1
    assert usage.billing_totals == counters
    assert usage.aggregate_agrees is True


@pytest.mark.parametrize(
    ("kind", "session_id", "seq"),
    [("custom", "session-1", 2), ("custom", "other", 2), ("custom", "session-1", 1), (None, "session-1", 2)],
)
def test_quoted_assistant_usage_is_not_a_turn(tmp_path: Path, kind: str | None, session_id: str, seq: int) -> None:
    counters = {"input": 10, "output": 2, "cacheRead": 3}
    store = _write_store(tmp_path / "agent.sqlite", turns=[counters], aggregate=counters)
    reply = json.loads(_turn_event(input_tokens=10, output_tokens=2, cache_read=3))
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "INSERT INTO transcript_events (session_id, seq, event_json) VALUES (?, ?, ?)",
            (session_id, seq, json.dumps({"type": kind, **reply})),
        )

    usage = read_store_usage(store)
    assert usage.requests == 1
    assert usage.billing_totals == counters
    assert usage.aggregate_agrees is True


def test_message_and_untyped_turn_with_same_usage_both_count(tmp_path: Path) -> None:
    counters = {"input": 10, "output": 2, "cacheRead": 3}
    store = _write_store(tmp_path / "agent.sqlite", turns=[counters], aggregate=None)
    reply = json.loads(_turn_event(input_tokens=10, output_tokens=2, cache_read=3))
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "INSERT INTO transcript_events (session_id, seq, event_json) VALUES (?, ?, ?)",
            ("session-1", 2, json.dumps({"type": "message", **reply})),
        )

    usage = read_store_usage(store)
    assert usage.requests == 2
    assert usage.billing_totals == {"input": 20, "output": 4, "cacheRead": 6}


def test_ambiguous_transcript_type_cannot_select_a_turn(tmp_path: Path) -> None:
    store = _write_store(tmp_path / "agent.sqlite", turns=[], aggregate=None)
    reply = _turn_event(input_tokens=10, output_tokens=2, cache_read=3)
    event = '{"type":"custom","type":"message",' + reply[1:]
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute("INSERT INTO transcript_events VALUES (?, ?, ?, ?)", ("session-1", 1, event, None))

    with pytest.raises(SqliteUsageError, match="duplicate billing field 'type'"):
        read_store_usage(store)


@pytest.mark.parametrize(
    "event",
    [
        '{"type":"custom","type":"message"}',
        '{"type":"custom","type":"message","message":{"role":"toolResult"}}',
        '{"type":"custom","message":{"role":"assistant","usage":{},"usage":{}}}',
    ],
)
def test_irrelevant_transcript_fields_do_not_invalidate_usage(tmp_path: Path, event: str) -> None:
    counters = {"input": 10, "output": 2, "cacheRead": 3}
    store = _write_store(tmp_path / "agent.sqlite", turns=[counters], aggregate=counters)
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute("INSERT INTO transcript_events VALUES (?, ?, ?, ?)", ("session-1", 2, event, None))

    usage = read_store_usage(store)
    assert usage.requests == 1
    assert usage.aggregate_agrees is True


def test_duplicate_tool_fields_do_not_invalidate_usage(tmp_path: Path) -> None:
    counters = {"input": 12, "output": 3, "cacheRead": 0}
    store = _write_store(tmp_path / "agent.sqlite", turns=[counters], aggregate=counters)
    with closing(sqlite3.connect(store)) as connection, connection:
        event = '{"message":{"role":"tool","usage":{"input":5,"input":8}}}'
        connection.execute("UPDATE transcript_events SET event_json = ? WHERE seq = 0", (event,))
        other = '{"type":"progress","data":{},"data":{}}'
        connection.execute("INSERT INTO trajectory_runtime_events VALUES (?)", (other,))

    usage = read_store_usage(store)
    assert usage.requests == 1
    assert usage.aggregate_agrees is True


def test_read_store_usage_sums_turns_and_defines_prompt_tokens_as_input_plus_cache_read(tmp_path: Path) -> None:
    store = _write_store(
        tmp_path / "openclaw-agent.sqlite",
        turns=[
            {"input": 100, "output": 10, "cacheRead": 1000, "cacheWrite": 5},
            {"input": 200, "output": 20, "cacheRead": 3000},
        ],
        aggregate={"input": 300, "output": 30, "cacheRead": 4000, "total": 4330},
    )

    usage = read_store_usage(store)

    assert usage.requests == 2
    assert usage.input_tokens == 300
    assert usage.output_tokens == 30
    assert usage.cache_read_tokens == 4000
    assert usage.cache_write_tokens == 5
    assert usage.prompt_tokens == 4300
    assert usage.session_id == "session-1"
    assert usage.aggregate_agrees is True


@pytest.mark.parametrize("missing_table", [False, True])
def test_read_store_usage_closes_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_table: bool
) -> None:
    store = _write_store(
        tmp_path / "store.sqlite",
        turns=[{"input": 11, "output": 2, "cacheRead": 3}],
        aggregate=None,
    )
    # Keep a reference so garbage collection cannot hide a leaked handle.
    with closing(sqlite3.connect(store)) as connection:
        if missing_table:
            connection.execute("DROP TABLE trajectory_runtime_events")
        monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: connection)
        if missing_table:
            with pytest.raises(SqliteUsageError, match="cannot read OpenClaw agent store"):
                read_store_usage(store)
        else:
            assert read_store_usage(store).prompt_tokens == 14

        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


@pytest.mark.parametrize(("before", "after", "agrees"), [(11, 23, True), (23, 11, False)])
def test_read_store_usage_compares_one_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: int, after: int, agrees: bool
) -> None:
    """A commit between queries must neither invent nor hide a disagreement."""
    store = _write_store(
        tmp_path / "store.sqlite",
        turns=[{"input": 11, "output": 2, "cacheRead": 3}],
        aggregate={"input": before, "output": 2, "cacheRead": 3, "total": before + 5},
    )
    read_turns = openclaw_sqlite._read_turns
    with closing(sqlite3.connect(store)) as writer, monkeypatch.context() as patch:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"

        def commit_after_turns(
            connection: sqlite3.Connection, store_path: Path
        ) -> tuple[str, list[openclaw_sqlite.TurnUsage]]:
            result = read_turns(connection, store_path)
            turn = _turn_event(input_tokens=23, output_tokens=2, cache_read=3)
            aggregate = {"input": after, "output": 2, "cacheRead": 3, "total": after + 5}
            event = json.dumps({"type": "model.completed", "data": {"usage": aggregate}})
            with writer:
                writer.execute("UPDATE transcript_events SET event_json = ? WHERE seq = 1", (turn,))
                writer.execute("UPDATE trajectory_runtime_events SET event_json = ?", (event,))
            return result

        patch.setattr(openclaw_sqlite, "_read_turns", commit_after_turns)
        usage = read_store_usage(store)

    assert usage.input_tokens == 11
    assert usage.aggregate_agrees is agrees
    assert usage.reported is not None and usage.reported["input"] == before
    latest = read_store_usage(store)
    assert latest.input_tokens == 23
    assert latest.aggregate_agrees is agrees
    assert latest.reported is not None and latest.reported["input"] == after


def test_read_store_usage_flags_a_disagreeing_aggregate_loudly(tmp_path: Path, caplog) -> None:
    """A schema drift must surface as a disagreement, not as a plausible total."""
    store = _write_store(
        tmp_path / "openclaw-agent.sqlite",
        turns=[{"input": 100, "output": 10, "cacheRead": 1000}],
        aggregate={"input": 999, "output": 10, "cacheRead": 1000, "total": 2009},
    )

    with caplog.at_level(logging.ERROR):
        usage = read_store_usage(store)

    assert usage.aggregate_agrees is False
    assert usage.input_tokens == 100, "the per-turn reading stays reportable despite the mismatch"
    assert "OPENCLAW_SQLITE_USAGE_MISMATCH" in caplog.text


def test_read_store_usage_reports_a_missing_aggregate_as_uncorroborated_not_wrong(tmp_path: Path) -> None:
    """An aborted run has no aggregate event; that is absent corroboration."""
    store = _write_store(
        tmp_path / "openclaw-agent.sqlite",
        turns=[{"input": 100, "output": 10, "cacheRead": 1000}],
        aggregate=None,
    )

    usage = read_store_usage(store)

    assert usage.reported is None
    assert usage.aggregate_agrees is None
    assert usage.prompt_tokens == 1100


def test_read_store_usage_rejects_a_file_without_a_transcript_table(tmp_path: Path) -> None:
    store = tmp_path / "not-openclaw.sqlite"
    connection = sqlite3.connect(store)
    with connection:
        connection.execute("CREATE TABLE unrelated (x INTEGER)")
    connection.close()

    with pytest.raises(SqliteUsageError, match="cannot read OpenClaw agent store"):
        read_store_usage(store)


def test_find_agent_stores_matches_the_observed_profile_layout(tmp_path: Path) -> None:
    store = _write_store(
        _profile_store(tmp_path, "astropy__astropy-12907"),
        turns=[{"input": 1, "output": 1, "cacheRead": 1}],
        aggregate=None,
    )

    assert find_agent_stores(tmp_path / "astropy__astropy-12907") == [store]


def test_read_profiles_usage_keys_instances_by_profile_directory_name(tmp_path: Path) -> None:
    _write_store(
        _profile_store(tmp_path, "instance-a"),
        turns=[{"input": 10, "output": 1, "cacheRead": 100}],
        aggregate={"input": 10, "output": 1, "cacheRead": 100, "total": 111},
    )
    _write_store(
        _profile_store(tmp_path, "instance-b"),
        turns=[{"input": 20, "output": 2, "cacheRead": 200}],
        aggregate={"input": 20, "output": 2, "cacheRead": 200, "total": 222},
    )

    usages = read_profiles_usage(tmp_path)

    assert sorted(usages) == ["instance-a", "instance-b"]
    assert usages["instance-b"].prompt_tokens == 220


def test_hard_linked_store_under_two_profiles_is_rejected(tmp_path: Path) -> None:
    profiles = tmp_path / "profiles"
    usage = {"input": 35, "output": 4, "cacheRead": 65}
    store = _write_store(_profile_store(profiles, "first"), turns=[usage], aggregate=usage)
    alias = _profile_store(profiles, "second")
    alias.parent.mkdir(parents=True)
    try:
        alias.hardlink_to(store)
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")

    with pytest.raises(SqliteUsageError, match="same SQLite store"):
        build_usage_report(arm="a", profiles_root=profiles)
    assert alias.samefile(store)

def test_profile_link_cannot_bill_one_store_twice(tmp_path: Path) -> None:
    usage = {"input": 10, "output": 1, "cacheRead": 100}
    _write_store(_profile_store(tmp_path, "case"), turns=[usage], aggregate=usage)
    try:
        (tmp_path / "current").symlink_to(tmp_path / "case", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")

    with pytest.raises(SqliteUsageError, match="same SQLite store"):
        build_usage_report(arm="a", profiles_root=tmp_path)


def test_distinct_stores_with_identical_session_and_usage_are_counted(tmp_path: Path) -> None:
    usage = {"input": 10, "output": 1, "cacheRead": 100}
    for case in ("first", "second"):
        _write_store(_profile_store(tmp_path, case), turns=[usage], aggregate=usage)

    report = build_usage_report(arm="a", profiles_root=tmp_path)

    assert report["totals"]["instances"] == 2
    assert report["totals"]["requests"] == 2
    assert report["totals"]["prompt_tokens"] == 220


def test_read_profiles_usage_fails_when_the_profiles_root_is_absent(tmp_path: Path) -> None:
    with pytest.raises(SqliteUsageError, match="profiles root not found"):
        read_profiles_usage(tmp_path / "never-ran")


def test_read_profiles_usage_fails_on_a_profile_holding_no_store(tmp_path: Path) -> None:
    """An empty profile means unreadable, not zero tokens spent."""
    (tmp_path / "instance-a" / "state").mkdir(parents=True)

    with pytest.raises(SqliteUsageError, match="no agent SQLite store"):
        read_profiles_usage(tmp_path)


def test_read_profiles_usage_fails_when_a_profile_holds_several_stores(tmp_path: Path) -> None:
    """Two agents in one profile make per-instance attribution ambiguous."""
    profile = tmp_path / "instance-a"
    for agent_id in ("agent-1", "agent-2"):
        _write_store(
            profile / "agents" / agent_id / "agent" / "openclaw-agent.sqlite",
            turns=[{"input": 1, "output": 1, "cacheRead": 1}],
            aggregate=None,
        )

    with pytest.raises(SqliteUsageError, match="holds 2 agent stores"):
        read_profiles_usage(tmp_path)


@pytest.mark.parametrize("requested", ["run%20A", "run#A"])
def test_build_usage_report_reads_the_literal_profile_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requested: str
) -> None:
    monkeypatch.chdir(tmp_path)
    for root, input_tokens in [(Path(requested), 100), (Path("run A"), 9000)]:
        usage = {"input": input_tokens, "output": 1, "cacheRead": 0}
        _write_store(
            _profile_store(root, "case"),
            session_id=root.name,
            turns=[usage],
            aggregate=usage,
        )

    report = build_usage_report(arm="a", profiles_root=Path(requested))
    assert report["instances"]["case"]["session_id"] == requested
    assert report["totals"]["input_tokens"] == 100
    assert report["instances"]["case"]["aggregate_agrees"] is True


def test_build_usage_report_ships_the_metric_definition_with_the_totals(tmp_path: Path) -> None:
    """Prompt volume alone supports opposite readings; requests must ride along."""
    _write_store(
        _profile_store(tmp_path, "instance-a"),
        turns=[
            {"input": 100, "output": 10, "cacheRead": 1000},
            {"input": 100, "output": 10, "cacheRead": 2000},
        ],
        aggregate={"input": 200, "output": 20, "cacheRead": 3000, "total": 3220},
    )

    report = build_usage_report(arm="c-headroom", profiles_root=tmp_path)

    assert report["arm"] == "c-headroom"
    assert report["totals"]["requests"] == 2
    assert report["totals"]["prompt_tokens"] == 3200
    assert report["totals"]["instances"] == 1
    assert report["totals"]["instances_with_disagreeing_aggregate"] == []
    assert report["totals"]["instances_without_aggregate"] == []
    assert "requests" in report["metric_definition"]["note"]
    assert report["instances"]["instance-a"]["turns"][1]["prompt_tokens"] == 2100


def test_build_usage_report_names_the_instances_whose_readings_did_not_corroborate(tmp_path: Path) -> None:
    _write_store(
        _profile_store(tmp_path, "instance-mismatch"),
        turns=[{"input": 100, "output": 10, "cacheRead": 1000}],
        aggregate={"input": 7, "output": 10, "cacheRead": 1000, "total": 1117},
    )
    _write_store(
        _profile_store(tmp_path, "instance-no-aggregate"),
        turns=[{"input": 100, "output": 10, "cacheRead": 1000}],
        aggregate=None,
    )

    report = build_usage_report(arm="c-headroom", profiles_root=tmp_path)

    assert report["totals"]["instances_with_disagreeing_aggregate"] == ["instance-mismatch"]
    assert report["totals"]["instances_without_aggregate"] == ["instance-no-aggregate"]


@pytest.mark.parametrize("field", ["input", "cacheRead", "output"])
@pytest.mark.parametrize("value", [None, "missing", "10", -1, True])
@pytest.mark.parametrize("table", ["transcript_events", "trajectory_runtime_events"])
def test_required_billing_fields_never_become_fabricated_zeroes(
    tmp_path: Path,
    field: str,
    value: object,
    table: str,
) -> None:
    store = _write_store(
        tmp_path / "agent.sqlite",
        turns=[{"input": 1, "output": 1, "cacheRead": 1}],
        aggregate={"input": 1, "output": 1, "cacheRead": 1},
    )
    with sqlite3.connect(store) as connection:
        event = json.loads(
            connection.execute(f"SELECT event_json FROM {table} WHERE event_json LIKE '%usage%'").fetchone()[0]
        )
        usage = event["message"]["usage"] if table == "transcript_events" else event["data"]["usage"]
        if value == "missing":
            usage.pop(field)
        else:
            usage[field] = value
        connection.execute(f"UPDATE {table} SET event_json = ? WHERE event_json LIKE '%usage%'", (json.dumps(event),))
    with pytest.raises(SqliteUsageError, match="billing field"):
        read_store_usage(store)


@pytest.mark.parametrize(("role", "session"), [("user", "session-1"), ("toolResult", "other")])
def test_non_assistant_usage_is_not_a_billed_turn(tmp_path: Path, role: str, session: str) -> None:
    store = _write_store(
        tmp_path / "openclaw-agent.sqlite",
        turns=[{"input": 10, "output": 2, "cacheRead": 3}],
        aggregate={"input": 10, "output": 2, "cacheRead": 3, "total": 15},
    )
    message = {"role": role, "usage": {"input": 90, "output": 8, "cacheRead": 7}}
    with sqlite3.connect(store) as connection:
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, ?)",
            (session, 2, json.dumps({"message": message}), "2026-07-28T00:00:02Z"),
        )

    usage = read_store_usage(store)
    assert usage.requests == 1
    assert usage.prompt_tokens == 13
    assert usage.aggregate_agrees is True


@pytest.mark.parametrize("second_input", [10, 20])
def test_token_report_rejects_duplicate_billed_sequence(tmp_path: Path, second_input: int) -> None:
    store = _write_store(
        _profile_store(tmp_path, "case"),
        turns=[
            {"input": 10, "output": 2, "cacheRead": 100},
            {"input": second_input, "output": 2, "cacheRead": 100},
        ],
        aggregate=None,
    )
    # Same usage can represent separate requests. Gaps are valid as well.
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("UPDATE transcript_events SET seq=7 WHERE seq=2")
    assert read_store_usage(store).requests == 2

    with closing(sqlite3.connect(store)) as db, db:
        db.execute("UPDATE transcript_events SET seq=1 WHERE seq=7")
    with pytest.raises(SqliteUsageError, match="duplicate billed sequence 1"):
        build_usage_report(arm="baseline", profiles_root=tmp_path)


@pytest.mark.parametrize("seq", [None, -1, "unrecorded"])
def test_token_report_rejects_unusable_billed_sequence(tmp_path: Path, seq: object) -> None:
    store = _write_store(
        tmp_path / "store.sqlite", turns=[{"input": 7, "output": 2, "cacheRead": 1}], aggregate=None
    )
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("UPDATE transcript_events SET seq=? WHERE seq=1", (seq,))
    with pytest.raises(SqliteUsageError, match="invalid billed sequence"):
        read_store_usage(store)


@pytest.mark.parametrize(
    "bad_arm", ["", "   ", "\t", "arm\nnext", "arm\x00id", "arm\x7f", "arm\u0085next", "arm\u009fid"]
)
def test_build_usage_report_rejects_invalid_arm_before_scanning_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_arm: str
) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(
        "swe_runner.trace_extraction.openclaw_sqlite.read_profiles_usage",
        lambda root: calls.append(root) or {},
    )
    missing_profiles = tmp_path / "does-not-exist"
    with pytest.raises(ValueError, match="non-empty string without control characters"):
        build_usage_report(arm=bad_arm, profiles_root=missing_profiles)
    assert calls == []


@pytest.mark.parametrize("arm_label", ["实验-A", "café-β", "arm-🚀"])
def test_build_usage_report_preserves_printable_unicode_arm(tmp_path: Path, arm_label: str) -> None:
    _write_store(
        _profile_store(tmp_path, "case"),
        turns=[{"input": 10, "output": 2, "cacheRead": 3}],
        aggregate={"input": 10, "output": 2, "cacheRead": 3, "total": 15},
    )
    report = build_usage_report(arm=arm_label, profiles_root=tmp_path)
    assert report["arm"] == arm_label


def test_deep_event_json_is_skipped_without_aborting_usage(tmp_path: Path) -> None:
    store = _write_store(
        tmp_path / "openclaw-agent.sqlite",
        turns=[{"input": 10, "output": 2, "cacheRead": 3}],
        aggregate={"input": 10, "output": 2, "cacheRead": 3, "total": 15},
    )
    deep = "[" * 10000 + "]" * 10000
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?, ?)",
            ("session-1", 2, deep, "2026-07-28T00:00:02Z"),
        )
        connection.execute("INSERT INTO trajectory_runtime_events VALUES (?)", (deep,))

    usage = read_store_usage(store)

    assert usage.requests == 1
    assert usage.input_tokens == 10
    assert usage.aggregate_agrees is True


@pytest.mark.parametrize("aggregate", [False, True])
def test_skip_undecodable_event_text(tmp_path: Path, aggregate: bool) -> None:
    counters = {"input": 17, "output": 3, "cacheRead": 5}
    store = _write_store(tmp_path / "agent.sqlite", turns=[counters], aggregate=counters)
    with closing(sqlite3.connect(store)) as connection, connection:
        if aggregate:
            connection.execute("INSERT INTO trajectory_runtime_events VALUES (CAST(x'ff' AS TEXT))")
        else:
            connection.execute("INSERT INTO transcript_events VALUES ('session-1', 2, CAST(x'ff' AS TEXT), '')")

    usage = read_store_usage(store)
    assert usage.requests == 1
    assert usage.prompt_tokens == 22
    assert usage.aggregate_agrees is True


def test_undecodable_billed_session_id_is_still_an_error(tmp_path: Path) -> None:
    counters = {"input": 17, "output": 3, "cacheRead": 5}
    store = _write_store(tmp_path / "agent.sqlite", turns=[counters], aggregate=counters)
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute("UPDATE transcript_events SET session_id = CAST(x'ff' AS TEXT) WHERE seq = 1")

    with pytest.raises(SqliteUsageError, match="session_id"):
        read_store_usage(store)


def test_mixed_compressed_transcript_matches_the_aggregate(tmp_path: Path) -> None:
    zstd = pytest.importorskip("compression.zstd")
    store = _write_store(
        tmp_path / "openclaw-agent.sqlite",
        turns=[{"input": 3, "output": 1, "cacheRead": 2}],
        aggregate={"input": 100, "output": 2, "cacheRead": 2},
    )
    message = {"role": "assistant", "content": "example " * 512, "usage": {"input": 97, "output": 1, "cacheRead": 0}}
    raw = json.dumps({"message": message}).encode()
    frame = zstd.compress(raw)
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("ALTER TABLE transcript_events ADD COLUMN event_zstd BLOB")
        db.execute("ALTER TABLE transcript_events ADD COLUMN event_utf8_bytes INTEGER")
        db.execute("INSERT INTO transcript_events VALUES ('session-1', 2, NULL, NULL, ?, ?)", (frame, len(raw)))
    usage = read_store_usage(store)
    assert usage.requests == 2
    assert usage.prompt_tokens == 102
    assert usage.aggregate_agrees is True

    for data, size in [(frame[:-1], len(raw)), (frame + frame, len(raw)), (frame, len(raw) - 1), (frame, len(raw) + 1)]:
        with closing(sqlite3.connect(store)) as db, db:
            db.execute("UPDATE transcript_events SET event_zstd = ?, event_utf8_bytes = ? WHERE seq = 2", (data, size))
        with pytest.raises(SqliteUsageError, match="event_zstd"):
            read_store_usage(store)


@pytest.mark.parametrize("size", [None, 0, 4194305])
def test_packed_turn_requires_bounded_original_size(tmp_path: Path, size: int | None) -> None:
    store = _write_store(tmp_path / "openclaw-agent.sqlite", turns=[], aggregate=None)
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("ALTER TABLE transcript_events ADD COLUMN event_zstd BLOB")
        db.execute("ALTER TABLE transcript_events ADD COLUMN event_utf8_bytes INTEGER")
        db.execute("INSERT INTO transcript_events VALUES ('session-1', 1, NULL, NULL, ?, ?)", (b"frame", size))
    with pytest.raises(SqliteUsageError, match="event_zstd"):
        read_store_usage(store)

def test_read_store_usage_validates_later_aggregates_after_first_mismatch(
    tmp_path: Path,
) -> None:
    counters = {"input": 12, "output": 3, "cacheRead": 0}
    mismatch = json.dumps(
        {"type": "model.completed", "data": {"usage": {"input": 13, "output": 3, "cacheRead": 0}}}
    )
    duplicate = (
        '{"type":"trace.artifacts","data":{"usage":'
        '{"input":12,"input":13,"output":3,"cacheRead":0}}}'
    )
    negative = (
        '{"type":"trace.artifacts","data":{"usage":'
        '{"input":12,"output":-1,"cacheRead":0}}}'
    )
    for index, (rows, key) in enumerate([
        ([mismatch, duplicate], "input"),
        ([duplicate, mismatch], "input"),
        ([mismatch, negative], "output"),
        ([negative, mismatch], "output"),
    ]):
        store = _write_store(
            tmp_path / f"openclaw-agent-{index}.sqlite", turns=[counters], aggregate=counters
        )
        with closing(sqlite3.connect(store)) as connection, connection:
            connection.execute("DELETE FROM trajectory_runtime_events")
            for row in rows:
                connection.execute(
                    "INSERT INTO trajectory_runtime_events VALUES (?)", (row,)
                )
        with pytest.raises(SqliteUsageError, match=key):
            read_store_usage(store)


def test_read_store_usage_keeps_first_valid_disagreement_in_either_order(
    tmp_path: Path,
) -> None:
    counters = {"input": 12, "output": 3, "cacheRead": 0}
    first = {"input": 13, "output": 3, "cacheRead": 0}
    second = {"input": 14, "output": 3, "cacheRead": 0}
    for rows in ([first, second], [second, first]):
        store = _write_store(
            tmp_path / f"order-{rows[0]['input']}.sqlite",
            turns=[counters],
            aggregate=counters,
        )
        with closing(sqlite3.connect(store)) as connection, connection:
            connection.execute("DELETE FROM trajectory_runtime_events")
            for usage in rows:
                connection.execute(
                    "INSERT INTO trajectory_runtime_events VALUES (?)",
                    (json.dumps({"type": "model.completed", "data": {"usage": usage}}),),
                )
        usage = read_store_usage(store)
        assert usage.aggregate_agrees is False
        assert usage.reported is not None
        assert usage.reported["input"] == rows[0]["input"]


def test_read_store_usage_ignores_invalid_aggregates_from_other_sessions(
    tmp_path: Path,
) -> None:
    counters = {"input": 12, "output": 3, "cacheRead": 0}
    store = _write_store(tmp_path / "scoped.sqlite", turns=[counters], aggregate=counters)
    duplicate = (
        '{"type":"trace.artifacts","data":{"usage":'
        '{"input":12,"input":13,"output":3,"cacheRead":0}}}'
    )
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute("ALTER TABLE trajectory_runtime_events ADD COLUMN session_id TEXT")
        connection.execute(
            "UPDATE trajectory_runtime_events SET session_id = ?", ("session-1",)
        )
        connection.execute(
            "INSERT INTO trajectory_runtime_events VALUES (?, ?)",
            (duplicate, "other-session"),
        )
    usage = read_store_usage(store)
    assert usage.aggregate_agrees is True
