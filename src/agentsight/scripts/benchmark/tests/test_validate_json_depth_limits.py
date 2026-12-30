"""Deeply nested capture metadata must not abort benchmark validation."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "single_run"))

import validate_results

DEEP_ARRAY = "[" * 20000 + "]" * 20000


def genai_database(path: Path, rows: list[tuple[str, str, int | None, str]]) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE genai_events ("
            "id INTEGER PRIMARY KEY, call_id TEXT, status TEXT, "
            "total_tokens INTEGER, event_json TEXT)"
        )
        connection.executemany(
            "INSERT INTO genai_events VALUES (?,?,?,?,?)",
            [(index, *row) for index, row in enumerate(rows, start=1)],
        )


def test_capture_status_treats_undecodable_json_as_missing_metadata() -> None:
    assert validate_results.capture_status("complete", DEEP_ARRAY) == "complete"
    assert validate_results.capture_status("pending", '{"metadata":') == "pending"
    assert (
        validate_results.capture_status(
            "complete", json.dumps({"metadata": {"abandon_reason": "evicted"}})
        )
        == "incomplete:evicted"
    )


def test_full_capture_read_keeps_rows_with_deep_event_json(tmp_path: Path) -> None:
    path = tmp_path / "capture.db"
    genai_database(
        path,
        [
            ("run-deep", "complete", 30, '{"request_id":"run-deep","n":' + DEEP_ARRAY + "}"),
            ("run-ok", "complete", 30, json.dumps({"request_id": "run-ok"})),
        ],
    )

    captured = validate_results.load_captured(path, "run-", {"run-deep", "run-ok"})

    assert captured["run-deep"] == [("complete", 30)]
    assert captured["run-ok"] == [("complete", 30)]


def test_incremental_capture_read_keeps_rows_with_deep_event_json(
    tmp_path: Path,
) -> None:
    path = tmp_path / "capture.db"
    genai_database(
        path,
        [
            ("run-deep", "complete", 30, DEEP_ARRAY),
            ("run-ok", "complete", 30, json.dumps({"request_id": "run-ok"})),
        ],
    )

    captured, genai_id, _, pending = validate_results.load_captured_incremental(
        path, "run-", None, 0, 0, set(), 30
    )

    assert captured["run-deep"] == [("complete", 30)]
    assert captured["run-ok"] == [("complete", 30)]
    assert genai_id == 2
    assert pending == set()


def test_deep_capture_json_does_not_hide_other_rows(tmp_path: Path) -> None:
    path = tmp_path / "capture.db"
    genai_database(
        path,
        [
            ("run-deep", "complete", 30, "[" * 20000 + "]" * 20000),
            ("run-one", "complete", 30, "{}"),
            ("run-two", "complete", 30, "{}"),
        ],
    )

    captured = validate_results.load_captured(path, "run-", {"run-one", "run-two"})
    report = validate_results.make_report(
        {"run-one", "run-two"}, {"run-one", "run-two"}, captured, 30
    )

    assert report["completeness_ratio"] == 1
    assert report["token_accuracy"] == 1


def test_ffi_receipt_with_deep_payload_is_recorded_as_unproven(tmp_path: Path) -> None:
    path = tmp_path / "ffi-events.log"
    request_id = "bench-run-0-0"
    path.write_text(
        'J\t{"messages":"[agentsight-benchmark:' + request_id + ']","n":' + DEEP_ARRAY + "}\n",
        encoding="utf-8",
    )

    captured, offset = validate_results.load_ffi_captured(path)

    assert captured == {request_id: [("error", None)]}
    assert offset == path.stat().st_size


def test_ffi_receipt_after_undecodable_payload_is_still_read(tmp_path: Path) -> None:
    path = tmp_path / "ffi-events.log"
    path.write_bytes(
        ('J\t{"n":' + DEEP_ARRAY + "}\n").encode()
        + b"T\tbench-run-0-1\t200\t42\t1\n"
    )

    captured, _ = validate_results.load_ffi_captured(path)

    assert captured == {"bench-run-0-1": [("complete", 42)]}


def test_non_object_token_usage_and_status_do_not_abort_receipts(
    tmp_path: Path,
) -> None:
    path = tmp_path / "ffi-events.log"
    call = {
        "metadata": {"request_id": "bench-run-0-2", "status_code": "not-a-number"},
        "token_usage": ["not", "an", "object"],
    }
    path.write_text("J\t" + json.dumps(call) + "\n", encoding="utf-8")

    captured, _ = validate_results.load_ffi_captured(path)

    assert captured == {"bench-run-0-2": [("error", None)]}


def test_find_request_ids_walks_deep_documents_without_recursion() -> None:
    node: dict[str, object] = {"request_id": "run-leaf"}
    for _ in range(3000):
        node = {"child": node}

    assert validate_results.find_request_ids(node) == {"run-leaf"}


def test_find_request_ids_decodes_nested_raw_body_strings() -> None:
    payload = json.dumps({"request_id": "run-inner"})
    for _ in range(4):
        payload = json.dumps({"request": {"raw_body": payload}})

    assert validate_results.find_request_ids(payload) == {"run-inner"}


def test_find_request_ids_ignores_undecodable_nested_strings() -> None:
    assert validate_results.find_request_ids({"raw_body": DEEP_ARRAY}) == set()
    assert validate_results.find_request_ids({"raw_body": "{not json"}) == set()
