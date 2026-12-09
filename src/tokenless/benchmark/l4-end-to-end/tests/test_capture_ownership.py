# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "assets/scripts/extract_tool_results.py"


def test_shared_call_ids_and_unlisted_profiles_have_no_claim_to_an_instance(
    tmp_path: Path,
) -> None:
    first, second, other = "owner__repo-12", "owner__repo-25", "owner__repo-123"
    profiles = tmp_path / "profiles"
    for iid, calls in [
        (first, ["shared_id", "unique_a", "unique_a"]),
        (second, ["unique_b", "shared_id"]),
        (other, ["outside_id"]),
    ]:
        profile = profiles / iid
        profile.mkdir(parents=True)
        events = [
            json.dumps({"message": {"role": "toolResult", "toolCallId": call}})
            for call in calls
        ]
        if iid == second:
            with sqlite3.connect(profile / "transcript.sqlite") as db:
                db.execute("CREATE TABLE transcript_events(event_json TEXT)")
                db.executemany(
                    "INSERT INTO transcript_events VALUES (?)",
                    [(event,) for event in events],
                )
        else:
            (profile / "session.jsonl").write_text("\n".join(events))
    manifest = tmp_path / "instances"
    manifest.write_text(f"{first}\n{second}\n")
    ids = ["shared_id", "unique_a", "unique_b", "outside_id", "missing_id"]

    def messages(prefix: str) -> list[dict]:
        return [
            {"role": "tool", "tool_call_id": call, "content": prefix + call}
            for call in ids
        ]

    log = tmp_path / "proxy.jsonl"
    log.write_text(
        json.dumps(
            {
                "timestamp": "2026-01-01T00:00:01Z",
                "request_messages": messages("original "),
                "compressed_messages": messages("short "),
            }
        )
    )
    output = tmp_path / "samples.json"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--arm",
            "c",
            "--since",
            "2026-01-01",
            "--output",
            str(output),
            "--proxy-log",
            str(log),
            "--profiles-dir",
            str(profiles),
            "--instance-list",
            str(manifest),
            "--min-chars",
            "0",
        ],
        check=True,
    )
    samples = json.loads(output.read_text())
    assert samples["changed_results"] == len(ids)
    assert {r["call_id"]: r["instance"] for r in samples["rows"]} == {
        "shared_id": "unknown",
        "unique_a": first,
        "unique_b": second,
        "outside_id": "unknown",
        "missing_id": "unknown",
    }


def test_stats_session_matches_the_complete_shard_id(tmp_path: Path) -> None:
    iid = "owner__repo-12"
    manifest = tmp_path / "instances"
    manifest.write_text(iid + "\ncustom.id\n")
    cases = [
        (iid, iid),
        (iid + "-1234abcd", iid),
        ("agent:main:custom.id-deadbeef", "custom.id"),
        ("owner__repo-123-abcd1234", "unknown"),
        ("prefix" + iid, "unknown"),
    ]
    db_path = tmp_path / "stats.db"
    with sqlite3.connect(db_path) as db:
        db.execute(
            "CREATE TABLE stats (id INTEGER, session_id TEXT, tool_use_id TEXT, before_text TEXT, "
            "after_text TEXT, content_type TEXT, recoverability TEXT, applied_operations TEXT, "
            "before_tokens INTEGER, after_tokens INTEGER, operation TEXT, timestamp_ns INTEGER)"
        )
        for index, (session, _) in enumerate(cases):
            db.execute(
                "INSERT INTO stats VALUES (?, ?, ?, ?, 'short', 'text', NULL, NULL, 10, 1, "
                "'compress-response', 1)",
                (index, session, str(index), f"long-{index}"),
            )
    output = tmp_path / "out.json"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--arm",
            "b",
            "--since",
            "1970-01-01",
            "--stats-db",
            str(db_path),
            "--instance-list",
            str(manifest),
            "--min-chars",
            "0",
            "--output",
            str(output),
        ],
        check=True,
    )
    assert [r["instance"] for r in json.loads(output.read_text())["rows"]] == [
        owner for _, owner in cases
    ]
