import json
import subprocess
import sys
from pathlib import Path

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


def test_deep_and_huge_proxy_lines_are_skipped(tmp_path: Path) -> None:
    log_path = tmp_path / "proxy.jsonl"
    depth = 20000
    log_path.write_text(
        "[" * depth + "]" * depth + "\n"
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
