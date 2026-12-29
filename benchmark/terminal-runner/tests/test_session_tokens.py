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

"""Check that only complete usage records advance the trial's token counters."""

import json
from pathlib import Path
from typing import Any

import pytest


def _message(**usage: object) -> bytes:
    return json.dumps({"type": "message", "message": {"usage": usage}}).encode()


def _collect(runner: Any, root: Path, *rows: bytes) -> dict[str, Any] | None:
    path = root / "agents/main/sessions/trial.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\n".join(rows))
    return runner.OpenClawExternalAgent()._collect_session_tokens(
        str(root), "main", "trial"
    )


def test_decode_each_session_row_once(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        b'\xef\xbb\xbf{"type":"session","id":"trial"}',
        _message(input=10, output=2, totalTokens=12),
        b'{"type":"message",',
        b'{"type":"message","message":{"role":"user"}}',
        b'{"type":"session","id":"trial"}',
        _message(input=8, output=1, totalTokens=9),
    ]
    loads = json.loads
    decoded = []

    def record(line: str, **kwargs: Any) -> Any:
        decoded.append(line)
        return loads(line, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(runner.json, "loads", record)
        report = _collect(runner, tmp_path, *rows)

    assert report is not None
    assert report["total_tokens"] == 21
    assert [row["input_delta"] for row in report["rounds"]] == [10, -2]
    lines = b"\n".join(rows).splitlines(keepends=True)
    assert decoded == [line.decode("utf-8-sig") for line in lines]


@pytest.mark.parametrize(
    "bad_row",
    [
        _message(input=1000, output="bad", totalTokens=10),
        _message(input=-1, output=1, totalTokens=10),
        _message(input=1, output=True, totalTokens=10),
        _message(input=1, output=1, totalTokens=True),
        _message(input=1.5, output=1, totalTokens=10),
        _message(input=float("nan"), output=1, totalTokens=10),
        b'{"type":"message","message":{"usage":{"input":1.0000000000000001,"totalTokens":2}}}',
        b'{"type":"message","message":{"usage":{"output":1e-400,"totalTokens":2}}}',
        b'{"type":"message","message":{"usage":{"input":9,"totalTokens":2.0000000000000001}}}',
        b'{"type":"message","message":{"usage":{"input":1e999999,"totalTokens":1}}}',
        b"[]",
        b'{"type":"message","message":["invalid"]}',
        b'{"type":"message","message":{"usage":"invalid"}}',
        b"\xff",
        b'{"type":"message",',
    ],
)
def test_rejected_row_changes_neither_totals_nor_deltas(
    runner: Any, tmp_path: Path, bad_row: bytes
) -> None:
    report = _collect(
        runner,
        tmp_path,
        _message(input=8, output=2, totalTokens=10),
        bad_row,
        _message(input=7, output=3, totalTokens=10),
    )
    assert report is not None
    assert report["num_rounds"] == 2
    assert report["total_input"] == 15
    assert report["total_output"] == 5
    assert report["total_tokens"] == 20
    assert report["avg_input_delta"] == -1
    rounds = report["rounds"]
    assert [r["round"] for r in rounds] == [1, 2]
    assert [r["input_delta"] for r in rounds] == [8, -1]
    assert [r["cumulative"] for r in rounds] == [10, 20]


@pytest.mark.parametrize("role", ["user", "toolResult", "system", None])
def test_only_assistant_and_legacy_usage_count(
    runner: Any, tmp_path: Path, role: str | None
) -> None:
    def row(speaker: str | None, tokens: int) -> bytes:
        usage = {"input": tokens, "totalTokens": tokens}
        message = {"role": speaker, "usage": usage}
        return json.dumps({"type": "message", "message": message}).encode()

    first = row("assistant", 8)
    other = row(role, 100)
    last = _message(input=7, output=3, totalTokens=10)
    expected = _collect(runner, tmp_path / "clean", first, last)
    assert expected is not None
    assert expected["num_rounds"] == 2
    assert _collect(runner, tmp_path / "mixed", first, other, last) == expected
    assert _collect(runner, tmp_path / "only", other) is None


@pytest.mark.parametrize("event_id", ["", " \t", "\u3000"])
def test_blank_event_ids_do_not_collapse_distinct_rounds(
    runner: Any, tmp_path: Path, event_id: str
) -> None:
    def event(inputs: int) -> bytes:
        row = json.loads(_message(input=inputs, output=1, totalTokens=inputs + 1))
        return json.dumps({**row, "id": event_id}).encode()

    report = _collect(runner, tmp_path, event(7), event(13))
    assert report is not None
    assert report["num_rounds"] == 2
    assert report["total_tokens"] == 22
    assert report["rounds"][1]["input_delta"] == 6


def test_replayed_event_id_counted_once_but_distinct_and_legacy_rows_remain(
    runner: Any, tmp_path: Path
) -> None:
    def event(event_id: str, **usage: object) -> bytes:
        payload = {
            "id": event_id,
            "type": "message",
            "message": {"role": "assistant", "usage": usage},
        }
        return json.dumps(payload).encode()

    report = _collect(
        runner,
        tmp_path,
        event("a", input=7, output=3, totalTokens=10),
        event("b", input=7, output=3, totalTokens=10),
        event("a", input=7, output=3, totalTokens=10),
        _message(input=7, output=3, totalTokens=10),
        _message(input=7, output=3, totalTokens=10),
    )
    assert report is not None
    assert report["num_rounds"] == 4
    assert report["total_input"] == 28
    assert report["total_output"] == 12
    assert report["total_tokens"] == 40
    assert [r["round"] for r in report["rounds"]] == [1, 2, 3, 4]


@pytest.mark.parametrize(
    ("field", "extra"),
    [
        (b'"id":', b'"id":"other"'),
        (b'"type":', b'"type":"session"'),
        (b'"message":', b'"message":{}'),
        (b'"role":', b'"role":"user"'),
        (b'"usage":', b'"usage":{}'),
        (b'"input":', b'"in\\u0070ut":7'),
        (b'"output":', b'"output":0'),
        (b'"totalTokens":', b'"totalTokens":0'),
    ],
)
def test_ambiguous_usage_does_not_consume_event_id(
    runner: Any, tmp_path: Path, field: bytes, extra: bytes
) -> None:
    first = _message(input=8, output=2, totalTokens=10)
    event = (
        b'{"type":"message","id":"b","message":{"role":"assistant",'
        b'"usage":{"input":997,"output":3,"totalTokens":1000}}}'
    )
    damaged = event.replace(field, extra + b"," + field)
    good = (
        b'{"type":"message","id":"b","message":'
        b'{"usage":{"input":7,"output":3,"totalTokens":10}}}'
    )
    expected = _collect(runner, tmp_path / "clean", first, good)
    assert expected is not None and expected["total_tokens"] == 20
    assert _collect(runner, tmp_path / "mixed", first, damaged, good, good) == expected
    assert _collect(runner, tmp_path / "only", damaged) is None


def test_duplicate_unrelated_metadata_preserves_usage(
    runner: Any, tmp_path: Path
) -> None:
    row = (
        b'{"type":"message","metadata":{"input":1,"input":2},'
        b'"message":{"usage":{"input":8,"output":2,"totalTokens":10}}}'
    )
    report = _collect(runner, tmp_path, row)
    assert report is not None and report["total_tokens"] == 10


def test_keep_existing_counter_defaults_and_total_gate(
    runner: Any, tmp_path: Path
) -> None:
    report = _collect(
        runner,
        tmp_path,
        _message(input=4.0, totalTokens=6),
        _message(input=20, output=3, totalTokens=0),
        _message(output=1, totalTokens=1),
    )
    assert report is not None
    assert report["num_rounds"] == 2
    assert report["total_tokens"] == 5
    assert report["final_input"] == 0


def test_no_usable_round_omits_report(runner: Any, tmp_path: Path) -> None:
    assert _collect(runner, tmp_path, _message(input=True, totalTokens=1)) is None


def test_decimal_session_counts_are_exact(runner: Any, tmp_path: Path) -> None:
    row = (
        b'{"type":"message","message":{"usage":'
        b'{"input":9007199254740993.0,"output":2e1,"totalTokens":9007199254741013}}}'
    )
    report = _collect(runner, tmp_path, row)
    assert report is not None
    assert report["total_tokens"] == 9007199254741013
