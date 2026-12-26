import datetime
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "assets" / "scripts" / "extract_tool_results.py"


def _ns(value: datetime.datetime) -> int:
    return int(value.timestamp()) * 1_000_000_000 + value.microsecond * 1000


def test_sqlite_recovery_since_compares_instants_not_offset_text(tmp_path: Path) -> None:
    since = datetime.datetime(2027, 1, 15, 8, 0, tzinfo=datetime.timezone.utc)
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
            (_ns(since) + 1, "x" * 300, "short"),
        )
        connection.execute(
            "CREATE TABLE retrieve_events (hash TEXT, outcome TEXT, tool_use_id TEXT, "
            "session_id TEXT, timestamp TEXT, timestamp_ns INTEGER)"
        )
        rows = [
            ("pre", datetime.datetime(2027, 1, 15, 7, 0, tzinfo=datetime.timezone.utc)),
            ("pre_plus8", datetime.datetime(2027, 1, 15, 14, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))),
            ("at", since),
            ("post", datetime.datetime(2027, 1, 15, 9, 0, tzinfo=datetime.timezone.utc)),
            ("post_minus5", datetime.datetime(2027, 1, 15, 4, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=-5)))),
        ]
        for key, when in rows:
            connection.execute(
                "INSERT INTO retrieve_events VALUES (?, 'hit', ?, 'case', ?, ?)",
                (key, f"call-{key}", when.isoformat(), _ns(when)),
            )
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
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    document = json.loads(output.read_text(encoding="utf-8"))
    assert [event["key"] for event in document["rows"][0]["recovery_events"]] == [
        "at",
        "post",
        "post_minus5",
    ]
