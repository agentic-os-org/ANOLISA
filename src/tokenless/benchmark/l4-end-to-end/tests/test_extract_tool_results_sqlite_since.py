import datetime
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "assets" / "scripts" / "extract_tool_results.py"
SINCE = datetime.datetime(2027, 1, 15, 8, 0, tzinfo=datetime.timezone.utc)
UNPARSEABLE = 2**63 - 1


def _ns(value: datetime.datetime) -> int:
    return int(value.timestamp()) * 1_000_000_000 + value.microsecond * 1000


def _database(tmp_path: Path, *, with_timestamp_ns: bool = True) -> Path:
    db = tmp_path / "stats.db"
    with sqlite3.connect(db) as connection:
        connection.execute(
            "CREATE TABLE stats (id INTEGER PRIMARY KEY, timestamp_ns INTEGER, operation TEXT, "
            "session_id TEXT, tool_use_id TEXT, before_text TEXT, after_text TEXT, "
            "content_type TEXT, recoverability TEXT, applied_operations TEXT, "
            "before_tokens INTEGER, after_tokens INTEGER)"
        )
        connection.execute(
            "INSERT INTO stats VALUES (1, ?, 'compress-response', 'case', 'call-1', ?, ?, "
            "'text', 'recoverable', '[]', 100, 10)",
            (_ns(SINCE) + 1, "x" * 300, "short"),
        )
        columns = (
            "id INTEGER PRIMARY KEY, hash TEXT, outcome TEXT, tool_use_id TEXT, "
            "session_id TEXT, timestamp TEXT, timestamp_ns INTEGER"
            if with_timestamp_ns
            else "id INTEGER PRIMARY KEY, hash TEXT, outcome TEXT, tool_use_id TEXT, "
            "session_id TEXT, timestamp TEXT"
        )
        connection.execute(f"CREATE TABLE retrieve_events ({columns})")
        if with_timestamp_ns:
            connection.execute(
                "CREATE INDEX idx_retrieve_events_instant ON retrieve_events(timestamp_ns, id)"
            )
    return db


def _capture(tmp_path: Path, db: Path, *extra: str) -> dict:
    instances = tmp_path / "instances.txt"
    instances.write_text("case\n", encoding="utf-8")
    output = tmp_path / "out.json"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--arm", "b",
            "--since", "2027-01-15T08:00:00Z",
            "--stats-db", str(db),
            "--instance-list", str(instances),
            "--output", str(output),
            *extra,
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(output.read_text(encoding="utf-8"))


def _run(tmp_path: Path, db: Path) -> list[str]:
    document = _capture(tmp_path, db)
    return [event["key"] for event in document["rows"][0]["recovery_events"]]


def test_sqlite_dry_run_predictions_are_not_changes(tmp_path: Path) -> None:
    db = _database(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("ALTER TABLE stats ADD COLUMN mode TEXT")
        connection.execute("UPDATE stats SET mode = 'dry-run'")
    document = _capture(tmp_path, db)
    assert document["changed_results"] == 0
    assert document["rows"] == []


def test_sqlite_filters_predictions_before_sampling(tmp_path: Path) -> None:
    db = _database(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("ALTER TABLE stats ADD COLUMN mode TEXT")
        connection.execute("UPDATE stats SET mode = 'dryrun', operation = 'compress-toon'")
        connection.executemany(
            "INSERT INTO stats (timestamp_ns, operation, session_id, tool_use_id, "
            "before_text, after_text, mode) VALUES (?, ?, 'case', ?, ?, 'short', ?)",
            [
                (_ns(SINCE), "compress-toon", "applied", "a" * 300, "active"),
                (_ns(SINCE), "compress-response", "legacy", "b" * 300, None),
            ],
        )
    document = _capture(tmp_path, db, "--max-rows", "1")
    assert document["changed_results"] == 2
    assert [row["call_id"] for row in document["rows"]] == ["applied"]


def test_sqlite_recovery_since_compares_instants_not_offset_text(tmp_path: Path) -> None:
    db = _database(tmp_path)
    with sqlite3.connect(db) as connection:
        rows = [
            ("pre", datetime.datetime(2027, 1, 15, 7, 0, tzinfo=datetime.timezone.utc)),
            ("pre_plus8", datetime.datetime(2027, 1, 15, 14, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))),
            ("at", SINCE),
            ("post", datetime.datetime(2027, 1, 15, 9, 0, tzinfo=datetime.timezone.utc)),
            ("post_minus5", datetime.datetime(2027, 1, 15, 4, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=-5)))),
        ]
        for key, when in rows:
            connection.execute(
                "INSERT INTO retrieve_events (hash, outcome, tool_use_id, session_id, timestamp, timestamp_ns) "
                "VALUES (?, 'hit', ?, 'case', ?, ?)",
                (key, f"call-{key}", when.isoformat(), _ns(when)),
            )
    assert _run(tmp_path, db) == ["at", "post", "post_minus5"]


def test_sqlite_recovery_text_fallback_matches_after_backfill(tmp_path: Path) -> None:
    db = _database(tmp_path)
    rows = [
        ("pre", datetime.datetime(2027, 1, 15, 7, 0, tzinfo=datetime.timezone.utc)),
        ("pre_plus8", datetime.datetime(2027, 1, 15, 14, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))),
        ("at", SINCE),
        ("post", datetime.datetime(2027, 1, 15, 9, 0, tzinfo=datetime.timezone.utc)),
        ("post_minus5", datetime.datetime(2027, 1, 15, 4, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=-5)))),
        ("malformed", "not-a-date"),
    ]
    with sqlite3.connect(db) as connection:
        for key, when in rows:
            timestamp = when.isoformat() if isinstance(when, datetime.datetime) else when
            connection.execute(
                "INSERT INTO retrieve_events (hash, outcome, tool_use_id, session_id, timestamp, timestamp_ns) "
                "VALUES (?, 'hit', ?, 'case', ?, NULL)",
                (key, f"call-{key}", timestamp),
            )
    expected = ["at", "post", "post_minus5"]
    assert _run(tmp_path, db) == expected
    with sqlite3.connect(db) as connection:
        for key, when in rows:
            key_ns = _ns(when) if isinstance(when, datetime.datetime) else UNPARSEABLE
            connection.execute(
                "UPDATE retrieve_events SET timestamp_ns = ? WHERE hash = ?",
                (key_ns, key),
            )
    assert _run(tmp_path, db) == expected


def test_sqlite_recovery_legacy_table_without_instant_column(tmp_path: Path) -> None:
    db = _database(tmp_path, with_timestamp_ns=False)
    rows = [
        ("pre", datetime.datetime(2027, 1, 15, 7, 0, tzinfo=datetime.timezone.utc)),
        ("pre_plus8", datetime.datetime(2027, 1, 15, 14, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))),
        ("at", SINCE),
        ("post", datetime.datetime(2027, 1, 15, 9, 0, tzinfo=datetime.timezone.utc)),
        ("post_minus5", datetime.datetime(2027, 1, 15, 4, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=-5)))),
        ("malformed", "not-a-date"),
    ]
    with sqlite3.connect(db) as connection:
        for key, when in rows:
            timestamp = when.isoformat() if isinstance(when, datetime.datetime) else when
            connection.execute(
                "INSERT INTO retrieve_events (hash, outcome, tool_use_id, session_id, timestamp) "
                "VALUES (?, 'hit', ?, 'case', ?)",
                (key, f"call-{key}", timestamp),
            )
    assert _run(tmp_path, db) == ["at", "post", "post_minus5"]
