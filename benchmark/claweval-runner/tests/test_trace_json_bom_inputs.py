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

"""BOM-prefixed ClawEval trace inputs stay readable for both grading readers."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner.pipeline import _grading_source, _read_grading_scores
from ce_runner.trace_json import parse_trace_event, read_trace_header

BOM = b"\xef\xbb\xbf"

TRACE_EVENTS = [
    {"type": "trace_start", "trace_id": "trial-7", "version": 1},
    {
        "type": "trace_end",
        "trace_id": "trial-7",
        "input_tokens": 41,
        "output_tokens": 12,
    },
    {
        "type": "grading_result",
        "trace_id": "trial-7",
        "grading_attempt_id": "attempt-a",
        "passed": True,
        "task_score": 0.75,
        "scores": {
            "completion": 0.5,
            "robustness": 1.0,
            "communication": 0.25,
            "safety": 1.0,
        },
    },
]


def _write_trace(path: Path, events: list[dict], *, bom: bool) -> Path:
    body = "".join(json.dumps(event) + "\n" for event in events).encode("utf-8")
    path.write_bytes((BOM if bom else b"") + body)
    return path


def test_parse_trace_event_drops_leading_bom_only() -> None:
    assert parse_trace_event(BOM + b'{"type": "trace_start"}') == {
        "type": "trace_start"
    }
    assert parse_trace_event(b'\xef\xbb\xbf\xef\xbb\xbf{"type":"x"}') is None
    assert parse_trace_event(BOM + b"not json") is None
    assert parse_trace_event(BOM + b"[1, 2]") is None
    assert parse_trace_event(BOM + b"\xff\xfe") is None


def test_read_grading_scores_stays_ast_self_contained_with_bom(tmp_path: Path) -> None:
    source_path = REPO_ROOT / "src" / "ce_runner" / "pipeline.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    body = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_read_grading_scores"
    ]
    assert len(body) == 1
    scope: dict[str, object] = {"json": json, "log": lambda *args, **kwargs: None}
    exec(
        compile(ast.Module(body=body, type_ignores=[]), str(source_path), "exec"),
        scope,
    )

    trace = _write_trace(tmp_path / "ast_bom.jsonl", TRACE_EVENTS, bom=True)
    scores, seen = scope["_read_grading_scores"](str(trace))

    assert seen is True
    assert scores["passed"] is True
    assert scores["task_score"] == 0.75


def test_read_trace_header_requires_a_trace_start_first_record(tmp_path: Path) -> None:
    start = tmp_path / "start.jsonl"
    _write_trace(start, TRACE_EVENTS, bom=True)
    with start.open("rb") as handle:
        assert read_trace_header(handle) == ("trial-7", True)

    other = tmp_path / "other.jsonl"
    _write_trace(other, [{"type": "trace_end", "trace_id": "trial-7"}], bom=True)
    with other.open("rb") as handle:
        assert read_trace_header(handle) == (None, False)

    broken = tmp_path / "broken.jsonl"
    broken.write_bytes(BOM + b"{oops\n")
    with broken.open("rb") as handle:
        assert read_trace_header(handle) == (None, False)

    empty = tmp_path / "empty.jsonl"
    empty.write_bytes(BOM)
    with empty.open("rb") as handle:
        assert read_trace_header(handle) == (None, False)


def test_grading_source_reads_bom_prefixed_trace_identity(tmp_path: Path) -> None:
    plain = _write_trace(tmp_path / "plain.jsonl", TRACE_EVENTS, bom=False)
    prefixed = _write_trace(tmp_path / "bom.jsonl", TRACE_EVENTS, bom=True)

    identity, trace_id = _grading_source(str(prefixed))
    assert identity is not None
    assert trace_id == "trial-7"
    assert _grading_source(str(plain))[1] == "trial-7"


def test_grading_scores_match_for_bom_and_plain_trace(tmp_path: Path) -> None:
    plain = _write_trace(tmp_path / "plain.jsonl", TRACE_EVENTS, bom=False)
    prefixed = _write_trace(tmp_path / "bom.jsonl", TRACE_EVENTS, bom=True)

    expected = _read_grading_scores(
        str(plain), expected_trace_id="trial-7", expected_attempt_id="attempt-a"
    )
    actual = _read_grading_scores(
        str(prefixed), expected_trace_id="trial-7", expected_attempt_id="attempt-a"
    )

    assert actual == expected
    scores, seen = actual
    assert seen is True
    assert scores["passed"] is True
    assert scores["task_score"] == 0.75
    assert scores["completion"] == 0.5
    assert scores["input_tokens"] == 41
    assert scores["output_tokens"] == 12


def test_bom_trace_still_rejects_foreign_trace_and_attempt(tmp_path: Path) -> None:
    prefixed = _write_trace(tmp_path / "bom.jsonl", TRACE_EVENTS, bom=True)

    scores, seen = _read_grading_scores(
        str(prefixed), expected_trace_id="trial-8", expected_attempt_id="attempt-a"
    )
    assert seen is False
    assert scores["passed"] is False

    scores, seen = _read_grading_scores(
        str(prefixed), expected_trace_id="trial-7", expected_attempt_id="attempt-b"
    )
    assert seen is False
    assert scores["passed"] is False
