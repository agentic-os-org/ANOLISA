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

"""The two terminal usage records should corroborate the same transcript."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app


def make_profile(root: Path, case: str, records: list[tuple[str, dict]]) -> Path:
    store = root / case / "agents" / case / "agent/openclaw-agent.sqlite"
    store.parent.mkdir(parents=True)
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("CREATE TABLE transcript_events(session_id TEXT, seq INTEGER, event_json TEXT)")
        db.execute("CREATE TABLE trajectory_runtime_events(event_json TEXT)")
        for seq, amount in enumerate((10, 20), 1):
            message = {"role": "assistant", "usage": {"input": amount, "output": 2, "cacheRead": 5}}
            db.execute(
                "INSERT INTO transcript_events VALUES (?, ?, ?)", ("sample", seq, json.dumps({"message": message}))
            )
        for event_type, usage in records:
            event = {"type": event_type, "data": {"usage": usage}}
            db.execute("INSERT INTO trajectory_runtime_events VALUES (?)", (json.dumps(event),))
    return store


def token_report(root: Path, target: Path):
    return CliRunner().invoke(
        app, ["token-report", "--profiles-dir", str(root), "--arm", "local", "--output", str(target)]
    )


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_token_report_does_not_create_store_sidecars(tmp_path: Path, suffix: str) -> None:
    root = tmp_path / "profiles"
    store = make_profile(root, "case", [])
    reserved = store.with_name(store.name + suffix)

    for target in (reserved, reserved / "report.json"):
        result = token_report(root, target)
        assert result.exit_code == 1, result.output
        assert "SQLite" in result.output
        assert not reserved.exists()

    neighbor = reserved.with_name(reserved.name + ".json")
    result = token_report(root, neighbor)
    assert result.exit_code == 0, result.output
    assert json.loads(neighbor.read_bytes())["totals"]["prompt_tokens"] == 40


def test_token_report_preserves_committed_turns_in_the_wal(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    store = make_profile(root, "case", [])
    wal = store.with_name(store.name + "-wal")
    with closing(sqlite3.connect(store)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        with writer:
            writer.execute(
                "INSERT INTO transcript_events SELECT session_id, 3, event_json FROM transcript_events WHERE seq = 1"
            )
        before = wal.read_bytes()
        result = token_report(root, wal)
        assert result.exit_code == 1, result.output
        assert "SQLite" in result.output
        assert wal.read_bytes() == before

        report = tmp_path / "report.json"
        result = token_report(root, report)
        assert result.exit_code == 0, result.output
        assert json.loads(report.read_bytes())["totals"]["prompt_tokens"] == 55


def test_token_report_rejects_hard_linked_store_under_two_profiles(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    store = make_profile(root, "first", [])
    target = tmp_path / "report.json"
    result = token_report(root, target)
    assert result.exit_code == 0, result.output
    original = target.read_bytes()
    assert json.loads(original)["totals"]["prompt_tokens"] == 40
    alias = root / "second" / "agents" / "second" / "agent/openclaw-agent.sqlite"
    alias.parent.mkdir(parents=True)
    try:
        alias.hardlink_to(store)
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")

    result = token_report(root, target)

    assert result.exit_code == 1, result.output
    assert "first" in result.output and "second" in result.output and "same SQLite store" in result.output
    assert target.read_bytes() == original
    assert alias.samefile(store)


@pytest.mark.parametrize("wrong_type", ["trace.artifacts", "model.completed"])
@pytest.mark.parametrize("wrong_first", [True, False], ids=["mismatch-first", "mismatch-last"])
def test_all_reported_billing_observations_must_match(tmp_path: Path, wrong_type: str, wrong_first: bool) -> None:
    root = tmp_path / "profiles"
    correct = {"input": 30, "output": 4, "cacheRead": 10}
    wrong = {**correct, "cacheRead": 3}
    other = "model.completed" if wrong_type == "trace.artifacts" else "trace.artifacts"
    records = [(wrong_type, wrong), (other, correct)]
    make_profile(root, "case-a", records if wrong_first else list(reversed(records)))
    make_profile(root, "case-b", [("model.completed", correct), ("trace.artifacts", correct)])
    target = tmp_path / "report.json"

    result = token_report(root, target)
    assert result.exit_code == 1, result.output
    report = json.loads(target.read_bytes())
    assert report["totals"]["instances_with_disagreeing_aggregate"] == ["case-a"]
    assert report["totals"]["requests"] == 4
    assert report["totals"]["prompt_tokens"] == 80
    first = report["instances"]["case-a"]
    assert first["aggregate_agrees"] is False
    assert first["reported_aggregate"]["cacheRead"] == 3
    assert report["instances"]["case-b"]["aggregate_agrees"] is True


def test_optional_totals_unrelated_events_and_an_aborted_case(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    correct = {"input": 30, "output": 4, "cacheRead": 10}
    make_profile(
        root,
        "complete",
        [
            ("other", {"input": 999}),
            ("model.completed", correct),
            ("trace.artifacts", {**correct, "total": 44}),
        ],
    )
    make_profile(root, "aborted", [])
    make_profile(root, "single", [("trace.artifacts", correct)])
    target = tmp_path / "report.json"

    result = token_report(root, target)
    assert result.exit_code == 0, result.output
    report = json.loads(target.read_bytes())
    assert report["totals"]["instances_without_aggregate"] == ["aborted"]
    assert report["totals"]["instances_with_disagreeing_aggregate"] == []
    assert report["instances"]["single"]["aggregate_agrees"] is True


@pytest.mark.parametrize("other_session_billed", [True, False], ids=["billed", "unbilled"])
def test_token_report_requires_one_billed_session(tmp_path: Path, other_session_billed: bool) -> None:
    root = tmp_path / "profiles"
    store = make_profile(root, "case-a", [])
    if other_session_billed:
        message = {"role": "assistant", "usage": {"input": 12, "output": 1, "cacheRead": 4}}
    else:
        message = {"role": "user", "content": "A session without a billed reply"}
    with closing(sqlite3.connect(store)) as db, db:
        db.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?)", ("other-session", 3, json.dumps({"message": message}))
        )
    target = tmp_path / "report.json"

    result = token_report(root, target)

    if other_session_billed:
        assert result.exit_code == 1, result.output
        assert "multiple billed sessions" in result.output
        assert not target.exists()
    else:
        assert result.exit_code == 0, result.output
        report = json.loads(target.read_bytes())
        assert report["totals"]["requests"] == 2
        assert report["totals"]["prompt_tokens"] == 40
        assert report["instances"]["case-a"]["session_id"] == "sample"
        assert report["totals"]["instances_without_aggregate"] == ["case-a"]


@pytest.mark.parametrize(
    ("foreign_input", "local_input", "agrees"),
    [(99, 30, True), (30, None, None), (30, 29, False), ("bad", 30, True)],
)
def test_aggregate_belongs_to_the_billed_session(
    tmp_path: Path, foreign_input: int | str, local_input: int | None, agrees: bool | None
) -> None:
    root = tmp_path / "profiles"
    store = make_profile(root, "case-a", [])
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("ALTER TABLE trajectory_runtime_events ADD COLUMN session_id TEXT")
        db.execute(
            "INSERT INTO transcript_events VALUES (?, ?, ?)",
            ("other", 1, json.dumps({"message": {"role": "user"}})),
        )
        for session, kind, amount in [
            ("other", "trace.artifacts", foreign_input),
            ("sample", "model.completed", local_input),
        ]:
            if amount is not None:
                usage = {"input": amount, "output": 4, "cacheRead": 10}
                event = {"type": kind, "data": {"usage": usage}}
                db.execute(
                    "INSERT INTO trajectory_runtime_events (session_id, event_json) VALUES (?, ?)",
                    (session, json.dumps(event)),
                )

    target = tmp_path / "report.json"
    result = token_report(root, target)
    assert result.exit_code == int(agrees is False), result.output
    report = json.loads(target.read_bytes())
    instance = report["instances"]["case-a"]
    assert instance["session_id"] == "sample"
    assert instance["aggregate_agrees"] is agrees
    assert report["totals"]["prompt_tokens"] == 40
    assert report["totals"]["instances_without_aggregate"] == (["case-a"] if agrees is None else [])
    if local_input is None:
        assert instance["reported_aggregate"] is None
    else:
        assert instance["reported_aggregate"]["input"] == local_input


@pytest.mark.parametrize(
    ("column", "billed_id", "foreign_input"),
    [
        ("SESSION_ID TEXT DEFAULT 'other'", "sample", 30),
        ("session_id TEXT COLLATE NOCASE DEFAULT 'SAMPLE'", "sample", 30),
        ("session_id TEXT COLLATE RTRIM DEFAULT 'sample '", "sample", 99),
        ("session_id NUMERIC DEFAULT 1", "001", 30),
        pytest.param(
            "session_id TEXT AS ('other')",
            "sample",
            30,
            marks=pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 31), reason="requires generated columns"),
        ),
    ],
)
def test_foreign_aggregate_requires_exact_session_id(
    tmp_path: Path, column: str, billed_id: str, foreign_input: int
) -> None:
    root = tmp_path / "profiles"
    usage = {"input": foreign_input, "output": 4, "cacheRead": 10}
    store = make_profile(root, "case", [("model.completed", usage)])
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("UPDATE transcript_events SET session_id = ?", (billed_id,))
        db.execute("ALTER TABLE trajectory_runtime_events ADD COLUMN " + column)

    target = tmp_path / "report.json"
    result = token_report(root, target)
    assert result.exit_code == 0, result.output
    report = json.loads(target.read_bytes())
    assert report["totals"]["instances_without_aggregate"] == ["case"]
    assert report["instances"]["case"]["aggregate_agrees"] is None
    assert report["instances"]["case"]["reported_aggregate"] is None
    assert report["totals"]["prompt_tokens"] == 40


def test_missing_turns_do_not_hide_nonzero_session_usage(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    store = make_profile(root, "case-a", [("model.completed", {"input": 30, "output": 4, "cacheRead": 10})])
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("ALTER TABLE trajectory_runtime_events ADD COLUMN session_id TEXT DEFAULT 'sample'")
        db.execute("DELETE FROM transcript_events")
    target = tmp_path / "report.json"
    result = token_report(root, target)
    assert result.exit_code == 1, result.output
    report = json.loads(target.read_bytes())
    assert report["totals"]["instances_with_disagreeing_aggregate"] == ["case-a"]

def test_invalid_packed_turn_preserves_report_and_store(tmp_path: Path) -> None:
    root = tmp_path / "profiles"
    target = tmp_path / "report.json"
    store = make_profile(root, "case", [])
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("ALTER TABLE transcript_events ADD COLUMN event_zstd BLOB")
        db.execute("ALTER TABLE transcript_events ADD COLUMN event_utf8_bytes INTEGER")
        db.execute("INSERT INTO transcript_events VALUES ('sample', 3, NULL, ?, 30)", (b"truncated",))
    before = store.read_bytes()
    target.write_bytes(b"previous")

    result = token_report(root, target)
    assert result.exit_code == 1
    assert "event_zstd" in result.output
    assert target.read_bytes() == b"previous"
    assert store.read_bytes() == before

    with closing(sqlite3.connect(store)) as db, db:
        db.execute("UPDATE transcript_events SET event_json = ? WHERE seq = 3", ('{"message":{"role":"user"}}',))
    assert token_report(root, target).exit_code == 0
    assert json.loads(target.read_bytes())["totals"]["requests"] == 2
