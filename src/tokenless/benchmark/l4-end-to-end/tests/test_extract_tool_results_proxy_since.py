from __future__ import annotations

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
    tmp_path: Path,
    entries: Sequence[object] | bytes,
    since: str = "2026-12-04T00:00:00Z",
) -> tuple[dict, str]:
    log_path = tmp_path / "proxy.jsonl"
    out_path = tmp_path / "results.json"
    if isinstance(entries, bytes):
        log_path.write_bytes(entries)
    else:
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
    data, _stderr = _run_proxy(tmp_path, entries)
    assert data["changed_results"] == 3
    assert [row["call_id"] for row in data["rows"]] == [
        "boundary_offset",
        "later_naive_utc",
        "later_z",
    ]


@pytest.mark.parametrize("separator", [" ", "\u0085", "\u2028", "\u2029"])
@pytest.mark.parametrize("escaped", [False, True])
def test_proxy_preserves_unicode_inside_json_strings(
    tmp_path: Path, separator: str, escaped: bool
) -> None:
    entry = _make_proxy_entry("call001", "2026-12-04T00:00:01Z")
    original = f"a{separator}b"
    entry["request_messages"][0]["content"] = original
    row = json.dumps(entry, ensure_ascii=escaped).encode("utf-8")

    data, _stderr = _run_proxy(tmp_path, b"{bad\r\n" + row + b"\r\n")

    assert data["changed_results"] == 1
    assert data["rows"][0]["original"] == original
    assert data["rows"][0]["compressed"] == "call001"


def test_proxy_accepts_utf8_bom(tmp_path: Path) -> None:
    entry = _make_proxy_entry("first", "2026-12-04T00:00:01Z")
    data, _stderr = _run_proxy(tmp_path, json.dumps(entry).encode("utf-8-sig"))
    assert data["rows"][0]["compressed"] == "first"
