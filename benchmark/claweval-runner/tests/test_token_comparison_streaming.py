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
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "compare_session_trace_tokens.py"
)
SPEC = importlib.util.spec_from_file_location("stream_token_comparison", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def _record(reader: str, text: str = "response") -> dict[str, Any]:
    message = {"role": "assistant", "content": [{"type": "text", "text": text}]}
    if reader == "session_totals":
        message["usage"] = {
            "input": 3,
            "output": 2,
            "totalTokens": 5,
            "cacheRead": 1,
            "cacheWrite": 2,
        }
        return {"message": message}
    return {
        "type": "message",
        "message": message,
        "usage": {"input_tokens": 3, "output_tokens": 2},
    }


@pytest.mark.parametrize("reader", ["session_totals", "trace_totals"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_counter_golden_values_and_tolerant_lines(
    tmp_path: Path, reader: str, newline: str
) -> None:
    path = tmp_path / "log.jsonl"
    lines = [
        "",
        "null",
        "[]",
        '"non-record"',
        "42",
        "false",
        json.dumps({"message": {"role": "user"}}),
        json.dumps(_record(reader)),
        json.dumps(_record(reader)),
    ]
    if reader == "trace_totals":
        lines.append(
            json.dumps(
                {
                    "type": "trace_end",
                    "model_input_tokens": 6,
                    "model_output_tokens": 4,
                    "total_tokens": 10,
                }
            )
        )
    path.write_bytes(newline.join(lines).encode("utf-8"))
    result = getattr(MODULE, reader)(path)
    expected = {"assistants": 2, "has_usage_evidence": True, "input": 6, "output": 4}
    if reader == "session_totals":
        expected.update(total=10, cache_read=2, cache_write=4, last_total=5, total_mismatch=False)
    else:
        expected.update(end_input=6, end_output=4, end_total=10)
    assert result == expected


@pytest.mark.parametrize("reader", ["session_totals", "trace_totals"])
def test_large_logs_use_less_memory_than_the_file(tmp_path: Path, reader: str) -> None:
    path = tmp_path / "large.jsonl"
    line = json.dumps(_record(reader, "x" * 8192)) + "\n"
    records = 1024
    with path.open("w", encoding="utf-8") as destination:
        for _ in range(records):
            destination.write(line)
    tracemalloc.start()
    try:
        result = getattr(MODULE, reader)(path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result["assistants"] == records
    assert (result["input"], result["output"]) == (3 * records, 2 * records)
    assert peak < path.stat().st_size // 2, f"peak={peak}, file={path.stat().st_size}"


@pytest.mark.parametrize("reader", ["session_totals", "trace_totals"])
def test_unicode_separators_inside_content_keep_one_record(
    tmp_path: Path, reader: str
) -> None:
    path = tmp_path / "unicode.jsonl"
    path.write_text(
        json.dumps(
            _record(reader, "first\u2028second\u2029third\u0085fourth"),
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    assert getattr(MODULE, reader)(path)["assistants"] == 1


@pytest.mark.parametrize(
    ("totals", "status"),
    [
        ([None, "5"], "ok"),
        ([5, 5], "ok"),
        ([5, 45], "session_total"),
        ([4, 6], "session_total"),  # Opposite errors cancel in the sum.
    ],
)
def test_uncached_session_totals_are_checked_per_turn(
    tmp_path, monkeypatch, capsys, totals, status
):
    run = tmp_path / "run"
    (run / "sessions").mkdir(parents=True)
    turns = []
    for total in totals:
        usage = {"input": 3, "output": 2}
        if total is not None:
            usage["totalTokens"] = total
        turns.append({"message": {"role": "assistant", "usage": usage}})
    (run / "sessions/a.session.jsonl").write_text(
        "\n".join(map(json.dumps, turns)), encoding="utf-8"
    )
    (run / "a.jsonl").write_text(
        (json.dumps(_record("trace_totals")) + "\n") * len(turns), encoding="utf-8"
    )
    output = tmp_path / "audit.csv"
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--root", str(tmp_path), "--csv", str(output)])
    MODULE.main()
    summary = capsys.readouterr().out.splitlines()
    assert f"  matched: {int(status == 'ok')}" in summary
    with output.open(encoding="utf-8", newline="") as source:
        assert [row["status"] for row in csv.DictReader(source)] == [status]


@pytest.mark.parametrize(
    ("end_counts", "status"),
    [
        ({"model_input_tokens": 3, "model_output_tokens": 2, "total_tokens": 5}, "ok"),
        ({"model_input_tokens": 3}, "ok"),
        ({"model_output_tokens": 2}, "ok"),
        ({"total_tokens": 5}, "ok"),
        ({"total_turns": 1}, "ok"),
        ({"total_turns": 0}, "trace_end_turns"),
        ([{"total_turns": 2}, {"total_turns": 1}], "trace_end_turns"),
        ([{"total_turns": 1}, {"total_turns": 2}], "trace_end_turns"),
        ([{"total_turns": 1}, {"total_turns": 1}], "ok"),
        ({"total_tokens": 9, "total_turns": 2}, "trace_end,trace_end_turns"),
        (
            [{"total_turns": 1}, {"total_turns": 2}, {"total_turns": -1}],
            "insufficient_evidence",
        ),
        ({"input_tokens": 3, "output_tokens": 2}, "ok"),
        ({"input_tokens": 99}, "trace_end"),
        ({"output_tokens": 99}, "trace_end"),
        ({"input_tokens": -1}, "insufficient_evidence"),
        ({"model_input_tokens": 99, "input_tokens": 3}, "trace_end"),
        ([{"total_tokens": -1}, {"total_tokens": 5}], "insufficient_evidence"),
        ([{"total_tokens": 5}, {"total_tokens": -1}], "insufficient_evidence"),
        ([{"total_tokens": 25}, {"total_tokens": 5}], "trace_end"),
        ([{"total_tokens": 5}, {"total_tokens": 25}], "trace_end"),
        ([{"total_tokens": 5}, {"total_tokens": 5}], "ok"),
        ([{"model_input_tokens": 99}, {"input_tokens": 3}], "trace_end"),
        ([{"output_tokens": 9}, {"total_tokens": 5}], "trace_end"),
        (
            [{"output_tokens": 2}, {"output_tokens": 9}, {"model_output_tokens": -1}],
            "insufficient_evidence",
        ),
        (
            {
                "model_input_tokens": 3,
                "model_output_tokens": 2,
                "input_tokens": 99,
                "output_tokens": 88,
                "total_tokens": 5,
            },
            "trace_end",
        ),
        ({"model_output_tokens": 9}, "trace_end"),
        (
            {"model_input_tokens": 3, "model_output_tokens": 2, "total_tokens": 900},
            "trace_end",
        ),
        (
            {"model_input_tokens": 9, "model_output_tokens": 8, "total_tokens": 17},
            "trace_end",
        ),
    ],
)
def test_offline_comparison_csv_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    end_counts: dict[str, int] | list[dict[str, int]],
    status: str,
) -> None:
    run = tmp_path / "run-one"
    sessions = run / "sessions"
    sessions.mkdir(parents=True)
    session = {
        "message": {
            "role": "assistant",
            "usage": {"input": 3, "output": 2, "totalTokens": 5},
        }
    }
    (sessions / "case-1.session.jsonl").write_text(
        json.dumps(session) + "\n", encoding="utf-8"
    )
    endings = [end_counts] if isinstance(end_counts, dict) else end_counts
    events = [_record("trace_totals")]
    events.extend({"type": "trace_end", **counts} for counts in endings)
    (run / "case-1.jsonl").write_text(
        "\n".join(map(json.dumps, events)), encoding="utf-8"
    )
    output = tmp_path / "comparison.csv"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "compare_session_trace_tokens.py",
            "--root",
            str(tmp_path),
            "--csv",
            str(output),
        ],
    )
    MODULE.main()
    summary = capsys.readouterr().out.splitlines()
    assert f"  matched: {int(status == 'ok')}" in summary
    reasons = status.split(",")
    end_mismatch = "trace_end" in reasons or "trace_end_turns" in reasons
    assert f"  trace_end_mismatch: {int(end_mismatch)}" in summary
    if "trace_end_turns" in reasons:
        wrong = next(end["total_turns"] for end in endings if end["total_turns"] != 1)
        assert any(f"n=1, end_turns={wrong}," in line for line in summary)
    assert (
        f"  insufficient_evidence: {int(status == 'insufficient_evidence')}" in summary
    )
    with output.open(encoding="utf-8", newline="") as source:
        rows = list(csv.DictReader(source))
    assert len(rows) == 1
    assert rows[0]["status"] == status
    assert rows[0]["session_input"] == rows[0]["trace_input"] == "3"
    if "trace_end" in reasons:
        # The CSV should show the discrepancy even when one alias is correct.
        assert any(
            row_value and row_value != str(measured)
            for row_value, measured in (
                (rows[0]["trace_end_input"], 3),
                (rows[0]["trace_end_output"], 2),
                (rows[0]["trace_end_total"], 5),
            )
        )


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("non-objects", "insufficient_evidence"),
        ("session-missing-usage", "insufficient_evidence"),
        ("trace-missing-usage", "insufficient_evidence"),
        ("partial-usage", "insufficient_evidence"),
        ("missing-count", "insufficient_evidence"),
        ("trace-end-only", "insufficient_evidence"),
        ("zero", "ok"),
        ("numeric-string-zero", "ok"),
        ("mismatch", "input"),
    ],
)
def test_cli_compares_only_measured_usage(tmp_path: Path, case: str, status: str) -> None:
    run = tmp_path / "run-one"
    sessions = run / "sessions"
    sessions.mkdir(parents=True)
    session = {"message": {"role": "assistant", "usage": {"input": 0, "output": 0}}}
    trace = {
        "type": "message",
        "message": {"role": "assistant"},
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }
    trace_end = {"type": "trace_end", "model_input_tokens": 0, "model_output_tokens": 0}
    session_rows: list[Any] = [session]
    trace_rows: list[Any] = [trace, trace_end]
    if case == "non-objects":
        session_rows = trace_rows = [None, [], "non-record", 42, False]
    elif case == "session-missing-usage":
        del session["message"]["usage"]
    elif case == "trace-missing-usage":
        del trace["usage"]
    elif case == "partial-usage":
        session_rows.append({"message": {"role": "assistant"}})
        trace_rows.insert(1, trace)
    elif case == "missing-count":
        del trace["usage"]["output_tokens"]
    elif case == "trace-end-only":
        trace_rows = [trace_end]
    elif case == "numeric-string-zero":
        session["message"]["usage"] = {
            "input": "0",
            "output": "0",
            "totalTokens": "0",
            "cacheRead": "0",
            "cacheWrite": "0",
        }
        trace_end.update(
            model_input_tokens="0", model_output_tokens="0", total_tokens="0"
        )
    elif case == "mismatch":
        session["message"]["usage"]["input"] = 1

    (sessions / "trial.session.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in session_rows), encoding="utf-8"
    )
    (run / "trial.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in trace_rows), encoding="utf-8"
    )
    output = tmp_path / "audit.csv"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path), "--detail", "--csv", str(output)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert f"[{status}] run-one/trial" in result.stdout, result.stdout
    assert f"  matched: {int(status == 'ok')}\n" in result.stdout
    insufficient = int(status == "insufficient_evidence")
    assert f"  insufficient_evidence: {insufficient}\n" in result.stdout
    with output.open(encoding="utf-8", newline="") as source:
        row, = csv.DictReader(source)
    assert row["status"] == status
    if status == "ok":
        fields = ("session_input", "session_output", "trace_input", "trace_output")
        assert [row[field] for field in fields] == ["0"] * 4


OPTIONAL_COUNTERS = [
    ("session_totals", "totalTokens", "total"),
    ("session_totals", "cacheRead", "cache_read"),
    ("session_totals", "cacheWrite", "cache_write"),
    ("trace_totals", "model_input_tokens", "end_input"),
    ("trace_totals", "model_output_tokens", "end_output"),
    ("trace_totals", "input_tokens", "end_input"),
    ("trace_totals", "output_tokens", "end_output"),
    ("trace_totals", "total_tokens", "end_total"),
    ("trace_totals", "total_turns", "end_turns"),
]


@pytest.mark.parametrize(("reader", "field", "result_field"), OPTIONAL_COUNTERS)
@pytest.mark.parametrize("value", [0, "0", 7, "7"])
def test_optional_counts_preserve_integer_values(
    tmp_path: Path, reader: str, field: str, result_field: str, value: Any
) -> None:
    record = _record(reader)
    records = [record]
    if reader == "session_totals":
        record["message"]["usage"][field] = value
    else:
        records.append({"type": "trace_end", field: value})
    path = tmp_path / "counts.jsonl"
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in records), encoding="utf-8"
    )
    result = getattr(MODULE, reader)(path)
    assert result["has_usage_evidence"] is True
    assert result[result_field] == int(value)


@pytest.mark.parametrize(("reader", "field", "_result_field"), OPTIONAL_COUNTERS)
@pytest.mark.parametrize(
    "value",
    [None, True, -1, 1.5, "unavailable", float("inf"), float("nan")],
)
def test_cli_keeps_healthy_trials_after_invalid_optional_count(
    tmp_path: Path, reader: str, field: str, _result_field: str, value: Any
) -> None:
    run = tmp_path / "run-one"
    sessions = run / "sessions"
    sessions.mkdir(parents=True)
    for stem in ("a-invalid", "b-healthy"):
        session = _record("session_totals")
        session["message"]["usage"].update(cacheRead=0, cacheWrite=0)
        trace = _record("trace_totals")
        trace_end = {
            "type": "trace_end",
            "model_input_tokens": 3,
            "model_output_tokens": 2,
            "total_tokens": 5,
        }
        if stem == "a-invalid":
            counters = (
                session["message"]["usage"] if reader == "session_totals" else trace_end
            )
            counters[field] = value
        (sessions / f"{stem}.session.jsonl").write_text(
            json.dumps(session) + "\n", encoding="utf-8"
        )
        (run / f"{stem}.jsonl").write_text(
            json.dumps(trace) + "\n" + json.dumps(trace_end) + "\n", encoding="utf-8"
        )

    output = tmp_path / "audit.csv"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--root",
            str(tmp_path),
            "--detail",
            "--csv",
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "  total_pairs: 2\n" in result.stdout
    assert "  matched: 1\n" in result.stdout
    assert "  insufficient_evidence: 1\n" in result.stdout
    assert "[ok] run-one/b-healthy" in result.stdout
    with output.open(encoding="utf-8", newline="") as source:
        rows = list(csv.DictReader(source))
    assert [(row["trial"], row["status"]) for row in rows] == [
        ("a-invalid", "insufficient_evidence"),
        ("b-healthy", "ok"),
    ]


@pytest.mark.parametrize("reader", ["session_totals", "trace_totals"])
def test_bom_and_invalid_bytes(
    tmp_path: Path, reader: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "audit.jsonl"
    row = json.dumps(_record(reader)).encode() + b"\n"
    path.write_bytes(b"\xef\xbb\xbf" + row + row)
    result = getattr(MODULE, reader)(path)
    assert (result["input"], result["output"]) == (6, 4)
    assert result["has_usage_evidence"]

    path.write_bytes(row + b"\xff\n" + row)
    result = getattr(MODULE, reader)(path)
    assert (result["input"], result["output"]) == (6, 4)
    assert not result["has_usage_evidence"]
    assert f"{path}:2" in capsys.readouterr().err


@pytest.mark.parametrize("reader", ["session_totals", "trace_totals"])
@pytest.mark.parametrize(
    "damaged",
    ['{"message":', '{"meta":[NaN]}', '{"cost":Infinity}', '{"latency":-Infinity}'],
)
def test_malformed_json_marks_token_evidence_incomplete(
    tmp_path: Path, reader: str, damaged: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "audit.jsonl"
    valid = json.dumps(_record(reader))
    read = getattr(MODULE, reader)

    # Blank separators and a valid final record without a newline still work.
    path.write_text(valid + "\n\n" + valid, encoding="utf-8")
    assert read(path)["has_usage_evidence"]

    # A damaged line between readable records must not look like a smaller,
    # complete transcript. Retain the neighboring counts for diagnostics.
    path.write_text(f"{valid}\n{damaged}\n{valid}", encoding="utf-8")
    result = read(path)
    assert (result["assistants"], result["input"], result["output"]) == (2, 6, 4)
    assert not result["has_usage_evidence"]
    assert f"{path}:2: malformed JSON record" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("reader", "ambiguous"),
    [
        (
            "session_totals",
            '{"message":{"role":"assistant","usage":{"input":99,"input":3,"output":2}}}',
        ),
        (
            "trace_totals",
            (
                '{"type":"message","message":{"role":"assistant"},'
                '"usage":{"input_tokens":99,"input_tokens":3,"output_tokens":2}}'
            ),
        ),
        (
            "trace_totals",
            '{"type":"trace_end","total_tokens":99,"total_tokens":5}',
        ),
    ],
)
def test_duplicate_fields_cannot_hide_token_mismatches(
    tmp_path: Path, reader: str, ambiguous: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "audit.jsonl"
    valid = json.dumps(_record(reader))
    path.write_text(ambiguous + "\n" + valid + "\n", encoding="utf-8")
    result = getattr(MODULE, reader)(path)
    assert not result["has_usage_evidence"]
    assert (result["assistants"], result["input"], result["output"]) == (1, 3, 2)
    assert f"{path}:1" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("records", "expected_evidence", "expected_counts"),
    [
        # Matching trace_id across header, message, and trace_end stays valid.
        (
            [
                {"type": "trace_start", "trace_id": "A"},
                {**_record("trace_totals"), "trace_id": "A"},
                {
                    "type": "trace_end",
                    "trace_id": "A",
                    "model_input_tokens": 3,
                    "model_output_tokens": 2,
                    "total_tokens": 5,
                },
            ],
            True,
            (1, 3, 2),
        ),
        # Legacy records without trace_id (or partial omission) remain valid.
        (
            [
                {"type": "trace_start", "trace_id": "A"},
                _record("trace_totals"),
            ],
            True,
            (1, 3, 2),
        ),
        # Header and message from different traces (#15922).
        (
            [
                {"type": "trace_start", "trace_id": "A"},
                {**_record("trace_totals"), "trace_id": "B"},
            ],
            False,
            (1, 3, 2),
        ),
        # Conflicting trace_id on trace_end or intermediate non-message event.
        (
            [
                {"type": "trace_start", "trace_id": "A"},
                {"type": "tool_call", "trace_id": "B"},
                {**_record("trace_totals"), "trace_id": "A"},
            ],
            False,
            (1, 3, 2),
        ),
        (
            [
                {"type": "trace_start", "trace_id": "A"},
                {**_record("trace_totals"), "trace_id": "A"},
                {
                    "type": "trace_end",
                    "trace_id": "B",
                    "model_input_tokens": 3,
                    "model_output_tokens": 2,
                    "total_tokens": 5,
                },
            ],
            False,
            (1, 3, 2),
        ),
        # Distinct types that compare equal in Python (1 vs True) or None vs str.
        (
            [
                {"type": "trace_start", "trace_id": 1},
                {**_record("trace_totals"), "trace_id": True},
            ],
            False,
            (1, 3, 2),
        ),
        (
            [
                {"type": "trace_start", "trace_id": None},
                {**_record("trace_totals"), "trace_id": "B"},
            ],
            False,
            (1, 3, 2),
        ),
        # Header omits trace_id; two later records disagree.
        (
            [
                {"type": "trace_start"},
                {**_record("trace_totals"), "trace_id": "A"},
                {**_record("trace_totals"), "trace_id": "B"},
            ],
            False,
            (2, 6, 4),
        ),
    ],
)
def test_trace_totals_rejects_conflicting_trace_ids_without_dropping_counts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    records: list[dict[str, Any]],
    expected_evidence: bool,
    expected_counts: tuple[int, int, int],
) -> None:
    path = tmp_path / "spliced.jsonl"
    path.write_text("\n".join(map(json.dumps, records)) + "\n", encoding="utf-8")
    result = MODULE.trace_totals(path)
    assert result["has_usage_evidence"] is expected_evidence
    assert (result["assistants"], result["input"], result["output"]) == expected_counts
    stderr = capsys.readouterr().err
    if expected_evidence:
        assert stderr == ""
    else:
        assert f"{path}: conflicting trace_id" in stderr


def test_cli_rejects_joined_sessions_even_when_active_usage_matches(tmp_path: Path) -> None:
    run = tmp_path / "run"
    sessions = run / "sessions"
    sessions.mkdir(parents=True)
    header = {"type": "session", "id": "A", "version": 3}
    turn = dict(_record("session_totals"), type="message", id="answer", parentId=None)
    turn["message"]["usage"] = {"input": 3, "output": 2, "totalTokens": 5}
    old = dict(turn, id="old")
    for stem, records in (
        ("joined", [header, old, dict(header, id="B"), turn]),
        ("late", [old, header, turn]),
        ("repeated", [header, header, turn]),
        ("single", [header, old, turn]),
        ("legacy", [turn]),
    ):
        (sessions / f"{stem}.session.jsonl").write_text(
            "\n".join(map(json.dumps, records)), encoding="utf-8"
        )
        (run / f"{stem}.jsonl").write_text(json.dumps(_record("trace_totals")), encoding="utf-8")

    output = tmp_path / "audit.csv"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path), "--csv", str(output)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    assert "  matched: 2\n" in result.stdout
    assert "  insufficient_evidence: 3\n" in result.stdout
    assert "joined.session.jsonl: second session header" in result.stderr
    assert "late.session.jsonl: message before session header" in result.stderr
    with output.open(encoding="utf-8", newline="") as source:
        rows = {row["trial"]: row for row in csv.DictReader(source)}
    for stem in ("joined", "repeated", "late"):
        assert rows[stem]["status"] == "insufficient_evidence"
        assert (rows[stem]["session_input"], rows[stem]["session_output"]) == ("3", "2")
    assert rows["single"]["status"] == rows["legacy"]["status"] == "ok"


def test_cli_marks_spliced_trace_pair_as_insufficient_evidence(tmp_path: Path) -> None:
    run = tmp_path / "run-one"
    sessions = run / "sessions"
    sessions.mkdir(parents=True)

    session_turn = {
        "message": {
            "role": "assistant",
            "usage": {"input": 3, "output": 2, "totalTokens": 5},
        }
    }
    for stem, trace_records in (
        (
            "a-spliced",
            [
                {"type": "trace_start", "trace_id": "A"},
                {**_record("trace_totals"), "trace_id": "B"},
            ],
        ),
        (
            "b-clean",
            [
                {"type": "trace_start", "trace_id": "A"},
                {**_record("trace_totals"), "trace_id": "A"},
            ],
        ),
    ):
        (sessions / f"{stem}.session.jsonl").write_text(
            json.dumps(session_turn) + "\n", encoding="utf-8"
        )
        (run / f"{stem}.jsonl").write_text(
            "\n".join(map(json.dumps, trace_records)) + "\n", encoding="utf-8"
        )

    output = tmp_path / "audit.csv"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--root",
            str(tmp_path),
            "--detail",
            "--csv",
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "  total_pairs: 2\n" in result.stdout
    assert "  matched: 1\n" in result.stdout
    assert "  insufficient_evidence: 1\n" in result.stdout
    with output.open(encoding="utf-8", newline="") as source:
        rows = list(csv.DictReader(source))
    assert [
        (row["trial"], row["status"], row["trace_assistants"], row["trace_input"], row["trace_output"])
        for row in rows
    ] == [
        ("a-spliced", "insufficient_evidence", "1", "3", "2"),
        ("b-clean", "ok", "1", "3", "2"),
    ]


def _turn_report(
    tmp_path: Path, session: list[dict], trace: list[dict], *flags: str
) -> tuple[str, dict[str, str]]:
    run = tmp_path / "run"
    sessions = run / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    for path, records in (
        (sessions / "trial.session.jsonl", session),
        (run / "trial.jsonl", trace),
    ):
        path.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
    report = tmp_path / "report.csv"
    result = subprocess.run(
        [
            sys.executable,
            "-S",
            str(SCRIPT),
            "--root",
            str(tmp_path),
            "--csv",
            str(report),
            *flags,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "private text" not in result.stdout + result.stderr + report.read_text()
    with report.open(encoding="utf-8", newline="") as stream:
        (row,) = csv.DictReader(stream)
    return result.stdout, row


def _turn(counts: tuple[int, int], *, trace: bool = False) -> dict:
    row = _record("trace_totals" if trace else "session_totals", "private text")
    row["type"] = "message"
    i, o = counts
    if trace:
        row["usage"] = {"input_tokens": i, "output_tokens": o}
    else:
        row["message"]["usage"] = {"input": i, "output": o}
    return row


@pytest.mark.parametrize("flags", [(), ("--per-turn",)])
def test_metadata_cannot_supply_an_extra_assistant_turn(
    tmp_path: Path, flags: tuple[str, ...]
) -> None:
    reply = _turn((7, 2))
    trace = [_turn((7, 2), trace=True)]
    # The active leaf links through a custom entry that quotes the reply.
    session = [
        {**reply, "id": "a", "parentId": None},
        {**reply, "type": "custom", "id": "b", "parentId": "a"},
        {"type": "message", "id": "c", "parentId": "b", "message": {"role": "user"}},
    ]
    _, row = _turn_report(tmp_path, session, trace, *flags)
    assert row["status"] == "ok"
    assert row["session_assistants"] == "1"
    assert (row["session_input"], row["session_output"]) == ("7", "2")

    output, row = _turn_report(tmp_path, session, trace * 2, *flags)
    assert "matched: 0" in output
    assert row["status"] == "assistants,input,output"


def test_header_alone_is_not_usage_evidence(tmp_path: Path) -> None:
    header = {**_turn((7, 2)), "type": "session"}
    trace = [_turn((7, 2), trace=True)]
    _, row = _turn_report(tmp_path, [header], trace, "--per-turn")
    assert row["status"] == "insufficient_evidence"
    assert row["session_assistants"] == "0"


@pytest.mark.parametrize("changed", [((50, 1), (11, 3)), ((12, 2), (49, 2))])
def test_per_turn_detects_canceling_differences(
    tmp_path: Path, changed: tuple[tuple[int, int], tuple[int, int]]
) -> None:
    session = [_turn(pair) for pair in ((0, 0), (11, 3), (50, 1))]
    trace = [_turn(pair, trace=True) for pair in ((0, 0), *changed)]
    summary, row = _turn_report(tmp_path, session, trace)
    assert row["status"] == "ok"
    assert "turn_usage_mismatch" not in summary
    assert "mismatched_turns" not in row

    output, row = _turn_report(tmp_path, session, trace, "--per-turn")
    assert row["status"] == "turn_usage"
    assert "turn_usage_mismatch: 1" in output and "matched: 0" in output
    for key, value in (
        ("mismatched_turns", 2),
        ("first_mismatch_turn", 2),
        ("first_session_input", 11),
        ("first_session_output", 3),
        ("first_trace_input", changed[0][0]),
        ("first_trace_output", changed[0][1]),
    ):
        assert row[key] == str(value)
        assert f"{key}={value}" in output


@pytest.mark.parametrize("order", ["timed", "gap", "tie", "envelope"])
def test_per_turn_orders_only_the_active_dialogue(tmp_path: Path, order: str) -> None:
    later, earlier = (7, 3), (0, 5)
    session = [
        {"type": "message", "message": {"role": "user", "timestamp": 1}},
        _turn(later),
        {"type": "message", "message": {"role": "user"}},
        _turn(earlier),
    ]
    for i, row in enumerate(session):
        row.update(id=str(i), parentId=str(i - 1) if i else None)
    # An undated prompt on an abandoned branch does not affect ordering.
    session[-1]["parentId"] = "1"
    session[1]["message"]["timestamp"] = 2000
    session[-1]["message"]["timestamp"] = 1000
    if order == "gap":
        session.append(
            {"type": "message", "id": "4", "parentId": "3", "message": {"role": "user"}}
        )
    elif order == "tie":
        session[-1]["message"]["timestamp"] = 2000
    elif order == "envelope":
        session[1]["timestamp"] = "2026-01-01T00:00:00.0000001Z"
        session[-1]["timestamp"] = "2026-01-01T08:00:00.0000002+08:00"
    # Metadata is outside the dialogue, even when it carries a message.
    session.insert(0, {"type": "session", "message": {"role": "user"}})
    ordered = (earlier, later) if order == "timed" else (later, earlier)
    trace = [_turn(pair, trace=True) for pair in ordered]
    output, row = _turn_report(tmp_path, session, trace, "--per-turn", "--detail")
    assert row["status"] == "ok" and row["mismatched_turns"] == "0"
    assert "mismatched_turns=0" in output
    assert row["first_mismatch_turn"] == ""


@pytest.mark.parametrize("missing", ["usage", "assistant"])
def test_per_turn_leaves_unaligned_counts_blank(tmp_path: Path, missing: str) -> None:
    session = [_turn((2, 1)), _turn((0, 0))]
    trace = [_turn((0, 0), trace=True), _turn((2, 1), trace=True)]
    if missing == "usage":
        del trace[0]["usage"]["input_tokens"]
        expected = "insufficient_evidence"
    else:
        session.pop()
        expected = "assistants"
    _, row = _turn_report(tmp_path, session, trace, "--per-turn")
    assert row["status"] == expected
    assert row["mismatched_turns"] == row["first_mismatch_turn"] == ""


@pytest.mark.parametrize("prior", ["message", "tool_dispatch", "trace_end", "grading_result"])
def test_late_header_preserves_counts_without_certifying_usage(tmp_path: Path, prior: str) -> None:
    trace = tmp_path / "late.jsonl"
    records = [{"type": prior}, {"type": "trace_start"}, _record("trace_totals")]
    trace.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    result = MODULE.trace_totals(trace)
    assert not result["has_usage_evidence"]
    assert (result["input"], result["output"]) == (3, 2)


@pytest.mark.parametrize("flags", [(), ("--per-turn",)])
@pytest.mark.parametrize("header", [{"type": "trace_start"}, {"type": "trace_start", "trace_id": "A"}])
def test_repeated_trace_start_keeps_counts_without_certifying_usage(
    tmp_path: Path, flags: tuple[str, ...], header: dict
) -> None:
    session = [_turn((3, 2)), _turn((4, 1))]
    trace = [header, _turn((3, 2), trace=True), header, _turn((4, 1), trace=True)]
    summary, row = _turn_report(tmp_path, session, trace, *flags)
    assert row["status"] == "insufficient_evidence"
    assert (row["trace_input"], row["trace_output"]) == ("7", "3")
    assert "  matched: 0\n" in summary
    if flags:
        assert row["mismatched_turns"] == ""

    del trace[2]
    _, recovered = _turn_report(tmp_path, session, trace, *flags)
    assert recovered["status"] == "ok"


@pytest.mark.parametrize("flags", [(), ("--per-turn",)])
@pytest.mark.parametrize("kind", ["message", "tool_dispatch", "media_load", "compact", "audit_snapshot"])
def test_execution_after_end_invalidates_matching_counts(
    tmp_path: Path, flags: tuple[str, ...], kind: str
) -> None:
    session = [_turn((3, 2))]
    turn = _turn((3, 2), trace=True)
    end = {"type": "trace_end", "total_tokens": 5, "total_turns": 1}
    grade = {"type": "grading_result"}
    before = [] if kind == "message" else [turn]
    late = turn if kind == "message" else {"type": kind}
    trace = [*before, end, grade, late]
    summary, row = _turn_report(tmp_path, session, trace, *flags)
    assert row["status"] == "insufficient_evidence"
    assert (row["trace_input"], row["trace_output"]) == ("3", "2")
    assert "  matched: 0\n" in summary

    _, restored = _turn_report(tmp_path, session, [*before, late, end, grade, grade], *flags)
    assert restored["status"] == "ok"


@pytest.mark.parametrize("per_turn", [False, True])
def test_audit_does_not_match_a_damaged_message_to_an_older_trace(
    tmp_path: Path, per_turn: bool
) -> None:
    run = tmp_path / "run"
    sessions = run / "sessions"
    sessions.mkdir(parents=True)
    for stem in ("session", "trace", "discarded"):
        reply = dict(_record("session_totals"), type="message")
        reply["message"]["usage"].update(cacheRead=0, cacheWrite=0)
        reply["message"]["content"] = None
        session = [reply]
        trace = [_record("trace_totals")]
        if stem == "session":
            session.append({"type": "message", "message": None})
        elif stem == "trace":
            trace.append({"type": "message", "message": [], "usage": {"input_tokens": 39}})
        else:
            session = [
                {"type": "message", "id": "old", "parentId": None, "message": False},
                dict(reply, id="retry", parentId=None),
                {"type": "custom", "id": "meta", "parentId": "retry", "message": None},
            ]
        for path, records in (
            (sessions / f"{stem}.session.jsonl", session),
            (run / f"{stem}.jsonl", trace),
        ):
            path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")

    output = tmp_path / "audit.csv"
    args = [sys.executable, str(SCRIPT), "--root", str(tmp_path), "--detail", "--csv", str(output)]
    if per_turn:
        args.append("--per-turn")
    result = subprocess.run(args, check=True, capture_output=True, text=True, timeout=30)
    assert "  matched: 1\n" in result.stdout
    assert "  insufficient_evidence: 2\n" in result.stdout
    with output.open(encoding="utf-8", newline="") as source:
        rows = {row["trial"]: row for row in csv.DictReader(source)}
    assert rows["discarded"]["status"] == "ok"
    for stem in ("session", "trace"):
        row = rows[stem]
        assert row["status"] == "insufficient_evidence"
        assert row["session_input"] == row["trace_input"] == "3"
        assert row["session_output"] == row["trace_output"] == "2"
        if per_turn:
            assert row["mismatched_turns"] == ""


@pytest.mark.parametrize("flags", [(), ("--per-turn",)])
def test_nonstandard_metadata_invalidates_matching_pair(tmp_path: Path, flags: tuple[str, ...]) -> None:
    session = _turn((3, 2))
    trace = _turn((3, 2), trace=True)
    metadata = {"type": "custom", "stats": {"latency": "Infinity"}}
    _, row = _turn_report(tmp_path, [session, metadata], [trace], *flags)
    assert row["status"] == "ok"

    metadata["stats"]["latency"] = float("inf")
    _, row = _turn_report(tmp_path, [session, metadata], [trace], *flags)
    assert row["status"] == "insufficient_evidence"
    assert row["session_input"] == row["trace_input"] == "3"
    assert row["session_output"] == row["trace_output"] == "2"
