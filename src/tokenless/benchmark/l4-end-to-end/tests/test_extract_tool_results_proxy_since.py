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
    assert res.stderr == ""
    assert len(res.stdout.splitlines()) == 1
    return json.loads(out_path.read_text(encoding="utf-8")), res.stdout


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
    data, summary = _run_proxy(tmp_path, entries)
    assert data["changed_results"] == 3
    assert [row["call_id"] for row in data["rows"]] == [
        "boundary_offset",
        "later_naive_utc",
        "later_z",
    ]
    assert summary.endswith(
        ", skipped 6 proxy records without a usable timestamp"
        f", skipped 1 proxy record before the capture window -> {tmp_path / 'results.json'}\n"
    )


@pytest.mark.parametrize(
    ("current", "unpaired"),
    [
        ({"request_messages": "invalid"}, 0),
        ({"compressed_messages": "invalid"}, 0),
        ({"compressed_messages": []}, 1),
        ({"compressed_messages": _make_proxy_entry("current")["request_messages"]}, 0),
    ],
)
def test_proxy_reports_timestamp_skips_even_if_current_record_yields_no_rows(
    tmp_path: Path, current: dict, unpaired: int
) -> None:
    record = _make_proxy_entry("current", "2026-12-04T00:00:00Z")
    record.update(current)
    entries = [*_invalid_timestamp_entries(), ["not a proxy record"], record]
    data, summary = _run_proxy(tmp_path, entries)
    assert data["changed_results"] == 0
    assert data["rows"] == []
    assert data["unpaired_tool_results"] == unpaired
    assert summary.endswith(
        f", {unpaired} original tool results unpaired"
        f", skipped 6 proxy records without a usable timestamp -> {tmp_path / 'results.json'}\n"
    )


@pytest.mark.parametrize(
    ("entries", "note"),
    [
        ([], ""),
        (
            [_make_proxy_entry("no_timestamp")],
            ", skipped 1 proxy record without a usable timestamp",
        ),
        (
            [_make_proxy_entry("old", "2026-12-03T23:59:59Z")] * 2,
            ", skipped 2 proxy records before the capture window",
        ),
    ],
)
def test_proxy_summary_distinguishes_empty_invalid_and_old_logs(
    tmp_path: Path, entries: list[dict], note: str
) -> None:
    data, summary = _run_proxy(tmp_path, entries)
    assert data["changed_results"] == 0
    assert summary == (
        "[capture] arm c: 0 changed tool results, 0 kept (0 without an instance)"
        f", 0 original tool results unpaired{note} -> {tmp_path / 'results.json'}\n"
    )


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


def test_deep_and_huge_proxy_lines_are_skipped(tmp_path: Path) -> None:
    log_path = tmp_path / "proxy.jsonl"
    depth = 20000
    log_path.write_text(
        "{broken\n"
        + "[" * depth + "]" * depth + "\n"
        + "[" + "9" * 5000 + "]\n"
        + json.dumps(_make_proxy_entry("after_deep", "2026-12-04T00:00:01Z"))
        + "\n",
        encoding="utf-8",
    )
    out_path = tmp_path / "results.json"
    res = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--arm",
            "c",
            "--since",
            "2026-12-04T00:00:00Z",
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
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert [row["call_id"] for row in data["rows"]] == ["after_deep"]
    assert "skipped" not in res.stdout
