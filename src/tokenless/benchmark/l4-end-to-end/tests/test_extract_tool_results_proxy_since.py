import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "assets" / "scripts" / "extract_tool_results.py"


def _make_proxy_entry(call_id: str, timestamp: object = ..., include_ts: bool = True) -> dict:
    message = {"role": "tool", "tool_call_id": call_id, "content": f"before-{call_id}"}
    row = {
        "request_messages": [message],
        "compressed_messages": [dict(message, content=call_id)],
    }
    if include_ts and timestamp is not ...:
        row["timestamp"] = timestamp
    return row


def _run_proxy(tmp_path: Path, entries: list[dict], since: str = "2026-12-04T00:00:00Z") -> dict:
    log_path = tmp_path / "proxy.jsonl"
    out_path = tmp_path / "results.json"
    log_path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--arm",
            "c",
            "--since",
            since,
            "--proxy-log",
            str(log_path),
            "--min-chars",
            "0",
            "--output",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    return json.loads(out_path.read_text(encoding="utf-8"))


def test_proxy_since_excludes_missing_malformed_and_non_string_timestamps(tmp_path: Path) -> None:
    entries = [
        _make_proxy_entry("missing_key", include_ts=False),
        _make_proxy_entry("null_ts", None),
        _make_proxy_entry("numeric_ts", 1700000000),
        _make_proxy_entry("bool_ts", True),
        _make_proxy_entry("empty_ts", ""),
        _make_proxy_entry("malformed_ts", "not-a-time"),
        _make_proxy_entry("old_ts", "2026-12-03T23:59:59Z"),
        _make_proxy_entry("boundary_offset", "2026-12-04T08:00:00+08:00"),
        _make_proxy_entry("later_naive_utc", "2026-12-04T00:00:01"),
        _make_proxy_entry("later_z", "2026-12-04T00:00:02Z"),
    ]
    data = _run_proxy(tmp_path, entries)
    assert data["changed_results"] == 3
    assert [row["call_id"] for row in data["rows"]] == [
        "boundary_offset",
        "later_naive_utc",
        "later_z",
    ]


def test_invalid_since_is_a_usage_error_without_traceback(tmp_path: Path) -> None:
    out_path = tmp_path / "results.json"
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--arm",
            "c",
            "--since",
            "not-a-date",
            "--proxy-log",
            str(tmp_path / "missing.jsonl"),
            "--output",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 2
    assert "Traceback" not in res.stderr
    assert "--since" in res.stderr
    assert not out_path.exists()


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param("with_timestamp_ns", id="with-timestamp-ns"),
        pytest.param("null_timestamp_ns", id="null-timestamp-ns-fallback"),
        pytest.param("legacy_no_timestamp_ns", id="legacy-without-timestamp-ns"),
    ],
)
@pytest.mark.parametrize(
    "since_arg",
    [
        pytest.param("2027-01-15T08:00:00Z", id="since-utc"),
        pytest.param("2027-01-15T16:00:00+08:00", id="since-plus8"),
    ],
)
def test_stats_recovery_events_filter_by_instant_not_rfc3339_text(
    tmp_path: Path, mode: str, since_arg: str
) -> None:
    db_path = tmp_path / "stats.db"
    instances_path = tmp_path / "instances.txt"
    out_path = tmp_path / "out.json"
    instances_path.write_text("case\n", encoding="utf-8")

    # 2027-01-15T08:00:00Z in Unix nanoseconds.
    at_ns = 1_800_000_000_000_000_000
    hour_ns = 3_600 * 1_000_000_000

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE stats (
                id INTEGER PRIMARY KEY,
                session_id TEXT,
                tool_use_id TEXT,
                operation TEXT,
                before_text TEXT,
                after_text TEXT,
                content_type TEXT,
                recoverability TEXT,
                applied_operations TEXT,
                before_tokens INTEGER,
                after_tokens INTEGER,
                timestamp_ns INTEGER
            )
            """
        )
        conn.execute(
            """
            INSERT INTO stats VALUES (
                1, 'case', 'call-1', 'compress-response', ?, ?,
                'text', 'retrievable', '["stash"]', 100, 30, ?
            )
            """,
            ("x" * 300, "x" * 50, at_ns + 1_000_000_000),
        )
        if mode == "legacy_no_timestamp_ns":
            conn.execute(
                """
                CREATE TABLE retrieve_events (
                    hash TEXT,
                    outcome TEXT,
                    tool_use_id TEXT,
                    session_id TEXT,
                    timestamp TEXT
                )
                """
            )
        else:
            conn.execute(
                """
                CREATE TABLE retrieve_events (
                    hash TEXT,
                    outcome TEXT,
                    tool_use_id TEXT,
                    session_id TEXT,
                    timestamp TEXT,
                    timestamp_ns INTEGER
                )
                """
            )

        # Include exact instants before, at, and after 2027-01-15T08:00:00Z across
        # UTC, +08:00, and -05:00 offsets plus a 1-ns pre-boundary event and a
        # malformed timestamp row.
        rows = [
            ("pre", "2027-01-15T07:00:00+00:00", at_ns - hour_ns),
            ("pre_plus8", "2027-01-15T14:00:00+08:00", at_ns - 2 * hour_ns),
            ("pre_1ns", "2027-01-15T07:59:59.999999999+00:00", at_ns - 1),
            ("at", "2027-01-15T08:00:00+00:00", at_ns),
            ("post", "2027-01-15T09:00:00+00:00", at_ns + hour_ns),
            ("post_minus5", "2027-01-15T04:00:00-05:00", at_ns + hour_ns),
            ("malformed", "not-a-timestamp", None),
        ]
        if mode == "with_timestamp_ns":
            # Also verify a row with only timestamp_ns (NULL text timestamp) is
            # accepted via the integer instant column, and a NULL-timestamp_ns
            # row falls back to offset-aware RFC3339 parsing in the same table.
            rows.extend(
                [
                    ("ns_only_pre", None, at_ns - 1),
                    ("ns_only_post", None, at_ns + 1),
                    ("mixed_null_ns_post", "2027-01-15T04:30:00-05:00", None),
                ]
            )
        for key, ts_text, ts_ns in rows:
            if mode == "legacy_no_timestamp_ns":
                conn.execute(
                    "INSERT INTO retrieve_events VALUES (?, 'hit', ?, 'case', ?)",
                    (key, f"retrieve-{key}", ts_text),
                )
            else:
                stored_ns = None if mode == "null_timestamp_ns" else ts_ns
                conn.execute(
                    "INSERT INTO retrieve_events VALUES (?, 'hit', ?, 'case', ?, ?)",
                    (key, f"retrieve-{key}", ts_text, stored_ns),
                )

    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--arm",
            "b",
            "--since",
            since_arg,
            "--stats-db",
            str(db_path),
            "--instance-list",
            str(instances_path),
            "--output",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert len(data["rows"]) == 1
    keys = [event["key"] for event in data["rows"][0]["recovery_events"]]
    expected = (
        ["at", "post", "post_minus5", "ns_only_post", "mixed_null_ns_post"]
        if mode == "with_timestamp_ns"
        else ["at", "post", "post_minus5"]
    )
    assert keys == expected
