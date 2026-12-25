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

import csv
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "compare_session_trace_tokens.py"
)
SPEC = importlib.util.spec_from_file_location("per_turn_token_comparison", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _session_message(
    timestamp: str | None,
    role: str,
    usage: dict[str, Any] | None = None,
    text: str = "secret-text",
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": role,
        "content": [{"type": "text", "text": text}],
    }
    if usage is not None:
        message["usage"] = usage
    event: dict[str, Any] = {"type": "message", "message": message}
    if timestamp is not None:
        event["timestamp"] = timestamp
    return event


def _trace_message(
    input_tokens: Any, output_tokens: Any, text: str = "secret-text"
) -> dict[str, Any]:
    return {
        "type": "message",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }


def _write_run(
    root: Path,
    session_rows: list[Any],
    trace_rows: list[Any],
    stem: str = "trial",
) -> Path:
    run = root / "run-one"
    (run / "sessions").mkdir(parents=True)

    def line(row: Any) -> str:
        return row if isinstance(row, str) else json.dumps(row)

    (run / "sessions" / f"{stem}.session.jsonl").write_text(
        "".join(line(row) + "\n" for row in session_rows), encoding="utf-8"
    )
    (run / f"{stem}.jsonl").write_text(
        "".join(line(row) + "\n" for row in trace_rows), encoding="utf-8"
    )
    return run


def _run_cli(root: Path, output: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--root",
            str(root),
            "--csv",
            str(output),
            *extra,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


def _csv_row(output: Path) -> dict[str, str]:
    with output.open(encoding="utf-8", newline="") as source:
        row, = csv.DictReader(source)
    return row


def test_per_turn_detects_swapped_usage_with_matching_totals(tmp_path: Path) -> None:
    session = [
        _session_message("2024-01-15T10:00:00Z", "user"),
        _session_message(
            "2024-01-15T10:00:05Z", "assistant", {"input": 11, "output": 3}
        ),
        _session_message(
            "2024-01-15T10:00:10Z", "assistant", {"input": 50, "output": 1}
        ),
    ]
    trace = [
        {"type": "trace_start", "trace_id": "t"},
        _trace_message(50, 1),
        _trace_message(11, 3),
        {
            "type": "trace_end",
            "trace_id": "t",
            "model_input_tokens": 61,
            "model_output_tokens": 4,
            "total_tokens": 65,
        },
    ]
    _write_run(tmp_path, session, trace)
    output = tmp_path / "audit.csv"
    result = _run_cli(tmp_path, output, "--per-turn")
    assert result.returncode == 0, result.stderr
    assert "  matched: 1\n" in result.stdout
    assert "  per_turn_mismatch: 1\n" in result.stdout
    assert "[mismatch] run-one/trial" in result.stdout
    assert "differing_turns=2" in result.stdout
    assert "first_diff=1" in result.stdout
    assert "session(in=11, out=3)" in result.stdout
    assert "trace(in=50, out=1)" in result.stdout
    assert "secret-text" not in result.stdout
    row = _csv_row(output)
    assert row["status"] == "ok"
    assert row["per_turn_status"] == "mismatch"
    assert row["per_turn_diff_count"] == "2"
    assert row["per_turn_first_diff"] == "1"
    assert row["per_turn_session_input"] == "11"
    assert row["per_turn_session_output"] == "3"
    assert row["per_turn_trace_input"] == "50"
    assert row["per_turn_trace_output"] == "1"
    assert "secret-text" not in output.read_text(encoding="utf-8")


def test_per_turn_matches_and_default_report_is_unchanged(tmp_path: Path) -> None:
    session = [
        _session_message("2024-01-15T10:00:00Z", "user"),
        _session_message(
            "2024-01-15T10:00:05Z", "assistant", {"input": 11, "output": 3}
        ),
        _session_message(
            "2024-01-15T10:00:10Z", "assistant", {"input": 50, "output": 1}
        ),
    ]
    trace = [
        {"type": "trace_start", "trace_id": "t"},
        _trace_message(11, 3),
        _trace_message(50, 1),
        {
            "type": "trace_end",
            "trace_id": "t",
            "model_input_tokens": 61,
            "model_output_tokens": 4,
        },
    ]
    _write_run(tmp_path, session, trace)
    default_output = tmp_path / "default.csv"
    default = _run_cli(tmp_path, default_output)
    assert default.returncode == 0, default.stderr
    assert "Per-turn" not in default.stdout
    assert "per_turn_status" not in default_output.read_text(encoding="utf-8")

    output = tmp_path / "audit.csv"
    result = _run_cli(tmp_path, output, "--per-turn")
    assert result.returncode == 0, result.stderr
    assert "  per_turn_ok: 1\n" in result.stdout
    assert "[ok] run-one/trial  differing_turns=0" in result.stdout
    row = _csv_row(output)
    assert row["per_turn_status"] == "ok"
    assert row["per_turn_diff_count"] == "0"
    assert row["per_turn_first_diff"] == ""


def test_per_turn_uses_converter_dialogue_order(tmp_path: Path) -> None:
    dated = tmp_path / "dated.jsonl"
    dated.write_text(
        "\n".join(
            map(
                json.dumps,
                [
                    _session_message("2024-01-15T10:00:00Z", "user"),
                    _session_message(
                        "2024-01-15T10:00:10Z", "assistant", {"input": 50, "output": 1}
                    ),
                    _session_message(
                        "2024-01-15T10:00:05Z", "assistant", {"input": 11, "output": 3}
                    ),
                ],
            )
        ),
        encoding="utf-8",
    )
    assert MODULE.session_turns(dated)["turns"] == [(11, 3), (50, 1)]

    undated = tmp_path / "undated.jsonl"
    undated.write_text(
        "\n".join(
            map(
                json.dumps,
                [
                    _session_message(None, "user"),
                    _session_message(None, "assistant", {"input": 50, "output": 1}),
                    _session_message(None, "assistant", {"input": 11, "output": 3}),
                ],
            )
        ),
        encoding="utf-8",
    )
    assert MODULE.session_turns(undated)["turns"] == [(50, 1), (11, 3)]


def test_per_turn_uses_active_session_branch(tmp_path: Path) -> None:
    session = tmp_path / "session.jsonl"
    events = [
        {"type": "session", "version": 3, "id": "session"},
        {
            "type": "message",
            "id": "u",
            "parentId": None,
            "message": {"role": "user", "content": "question"},
        },
        {
            "type": "message",
            "id": "a",
            "parentId": "u",
            "message": {
                "role": "assistant",
                "content": "first",
                "usage": {"input": 11, "output": 3},
            },
        },
        {
            "type": "message",
            "id": "old",
            "parentId": "a",
            "message": {
                "role": "assistant",
                "content": "discarded",
                "usage": {"input": 99, "output": 99},
            },
        },
        {
            "type": "message",
            "id": "b",
            "parentId": "a",
            "message": {
                "role": "assistant",
                "content": "second",
                "usage": {"input": 50, "output": 1},
            },
        },
    ]
    session.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    assert MODULE.session_turns(session)["turns"] == [(11, 3), (50, 1)]


@pytest.mark.parametrize(
    ("case", "session_rows", "trace_rows"),
    [
        (
            "session-missing-usage",
            [
                _session_message("2024-01-15T10:00:00Z", "assistant", {"input": 11, "output": 3}),
                _session_message("2024-01-15T10:00:05Z", "assistant"),
            ],
            [_trace_message(11, 3), _trace_message(50, 1)],
        ),
        (
            "trace-missing-usage",
            [
                _session_message("2024-01-15T10:00:00Z", "assistant", {"input": 11, "output": 3}),
                _session_message("2024-01-15T10:00:05Z", "assistant", {"input": 50, "output": 1}),
            ],
            [
                _trace_message(11, 3),
                {"type": "message", "message": {"role": "assistant"}},
            ],
        ),
        (
            "malformed-json",
            [
                _session_message("2024-01-15T10:00:00Z", "assistant", {"input": 11, "output": 3}),
                "{broken",
            ],
            [_trace_message(11, 3)],
        ),
        (
            "conflicting-trace-id",
            [
                _session_message("2024-01-15T10:00:00Z", "assistant", {"input": 11, "output": 3}),
            ],
            [
                {"type": "trace_start", "trace_id": "a"},
                dict(_trace_message(11, 3), trace_id="b"),
            ],
        ),
    ],
)
def test_per_turn_keeps_incomplete_evidence_distinct(
    tmp_path: Path,
    case: str,
    session_rows: list[Any],
    trace_rows: list[Any],
) -> None:
    _write_run(tmp_path, session_rows, trace_rows)
    output = tmp_path / f"{case}.csv"
    result = _run_cli(tmp_path, output, "--per-turn")
    assert result.returncode == 0, result.stderr
    assert "  per_turn_insufficient_evidence: 1\n" in result.stdout
    assert "[insufficient_evidence] run-one/trial" in result.stdout
    row = _csv_row(output)
    assert row["per_turn_status"] == "insufficient_evidence"
    assert row["per_turn_diff_count"] == ""
    assert row["per_turn_first_diff"] == ""


def test_per_turn_reports_missing_files_and_extra_turns(tmp_path: Path) -> None:
    session = [
        _session_message("2024-01-15T10:00:00Z", "assistant", {"input": 11, "output": 3}),
    ]
    trace = [_trace_message(11, 3), _trace_message(50, 1)]
    _write_run(tmp_path, session, trace)
    output = tmp_path / "extra.csv"
    result = _run_cli(tmp_path, output, "--per-turn")
    assert result.returncode == 0, result.stderr
    assert "differing_turns=1" in result.stdout
    assert "first_diff=2" in result.stdout
    assert "session(in=None, out=None)" in result.stdout
    assert "trace(in=50, out=1)" in result.stdout
    row = _csv_row(output)
    assert row["per_turn_status"] == "mismatch"
    assert row["per_turn_session_input"] == ""
    assert row["per_turn_trace_input"] == "50"

    missing_root = tmp_path / "missing"
    run = missing_root / "run-one"
    (run / "sessions").mkdir(parents=True)
    (run / "sessions" / "trial.session.jsonl").write_text(
        json.dumps(session[0]) + "\n", encoding="utf-8"
    )
    missing_output = tmp_path / "missing.csv"
    missing = _run_cli(missing_root, missing_output, "--per-turn")
    assert missing.returncode == 0, missing.stderr
    assert "[missing_trace] run-one/trial" in missing.stdout
    assert _csv_row(missing_output)["per_turn_status"] == "missing_trace"


def test_per_turn_accepts_numeric_string_counts(tmp_path: Path) -> None:
    session = [
        _session_message(
            "2024-01-15T10:00:00Z", "assistant", {"input": "11", "output": "3"}
        ),
    ]
    trace = [_trace_message("11", "3")]
    _write_run(tmp_path, session, trace)
    output = tmp_path / "strings.csv"
    result = _run_cli(tmp_path, output, "--per-turn")
    assert result.returncode == 0, result.stderr
    assert "  per_turn_ok: 1\n" in result.stdout
    assert _csv_row(output)["per_turn_status"] == "ok"
