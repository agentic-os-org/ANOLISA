import json
import subprocess
import sys
from collections.abc import Sequence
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


def _run_proxy(
    tmp_path: Path, entries: Sequence[object], since: str = "2026-12-04T00:00:00Z"
) -> tuple[dict, str]:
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
    return json.loads(out_path.read_text(encoding="utf-8")), res.stderr


def _invalid_timestamp_entries() -> list[dict]:
    return [
        _make_proxy_entry("missing_key", include_ts=False),
        _make_proxy_entry("null_ts", None),
        _make_proxy_entry("numeric_ts", 1700000000),
        _make_proxy_entry("bool_ts", True),
        _make_proxy_entry("empty_ts", ""),
        _make_proxy_entry("malformed_ts", "not-a-time"),
    ]


def test_proxy_since_excludes_missing_malformed_and_non_string_timestamps(
    tmp_path: Path,
) -> None:
    entries = _invalid_timestamp_entries() + [
        _make_proxy_entry("old_ts", "2026-12-03T23:59:59Z"),
        _make_proxy_entry("boundary_offset", "2026-12-04T08:00:00+08:00"),
        _make_proxy_entry("later_naive_utc", "2026-12-04T00:00:01"),
        _make_proxy_entry("later_z", "2026-12-04T00:00:02Z"),
    ]
    data, stderr = _run_proxy(tmp_path, entries)
    assert stderr == ""
    assert data["changed_results"] == 3
    assert [row["call_id"] for row in data["rows"]] == [
        "boundary_offset",
        "later_naive_utc",
        "later_z",
    ]


def test_proxy_reports_invalid_timestamps_when_capture_has_no_current_records(
    tmp_path: Path,
) -> None:
    entries = [
        *_invalid_timestamp_entries(),
        _make_proxy_entry("old_ts", "2026-12-03T23:59:59Z"),
        ["not a proxy record"],
    ]
    data, stderr = _run_proxy(tmp_path, entries)
    assert data["changed_results"] == 0
    assert data["rows"] == []
    assert stderr == (
        "[capture] arm c: skipped 6 proxy records without a usable timestamp\n"
    )


def test_proxy_with_current_unchanged_result_does_not_warn(tmp_path: Path) -> None:
    current = _make_proxy_entry("unchanged", "2026-12-04T00:00:00Z")
    current["compressed_messages"] = current["request_messages"]
    data, stderr = _run_proxy(tmp_path, _invalid_timestamp_entries() + [current])
    assert data["changed_results"] == 0
    assert stderr == ""


@pytest.mark.parametrize(
    "entries", ([], [_make_proxy_entry("old_ts", "2026-12-03T23:59:59Z")])
)
def test_proxy_empty_and_old_records_do_not_warn(
    tmp_path: Path, entries: list[dict]
) -> None:
    data, stderr = _run_proxy(tmp_path, entries)
    assert data["changed_results"] == 0
    assert stderr == ""
