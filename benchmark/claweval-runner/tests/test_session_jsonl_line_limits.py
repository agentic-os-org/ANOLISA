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

"""Regression tests for non-object session JSONL lines."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

RUNNER_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RUNNER_ROOT / "src"))

ANSWER = '{"type":"message","message":{"role":"assistant","content":"report"}}'
HEADER = '{"type":"session","version":3,"id":"a"}'


@pytest.mark.parametrize(
    "line",
    ["123", "null", "true", '"diagnostic"', "[]", '[1, 2, "progress"]'],
    ids=["number", "null", "bool", "string", "empty-array", "array"],
)
def test_converter_ignores_non_object_session_lines(tmp_path: Path, line: str) -> None:
    from ce_runner.session_order import dialogue_messages
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    session.write_text(f"{line}\n{ANSWER}\n{line}\n", encoding="utf-8")
    output = tmp_path / "trace.jsonl"

    convert_session_to_trace(
        str(session), {"task_id": "T001"}, str(output), preloaded_audit_data={}
    )

    saved = [json.loads(row) for row in output.read_bytes().splitlines()]
    assert saved[-1]["final_text"] == "report"
    assert len(list(dialogue_messages(str(session)))) == 1


def test_non_object_lines_do_not_affect_session_boundary(tmp_path: Path) -> None:
    from ce_runner.session_trace_converter import convert_session_to_trace

    session = tmp_path / "session.jsonl"
    session.write_text(
        f'{HEADER}\n123\n{ANSWER}\nnull\n', encoding="utf-8"
    )
    output = tmp_path / "trace.jsonl"

    convert_session_to_trace(
        str(session), {"task_id": "T001"}, str(output), preloaded_audit_data={}
    )

    saved = [json.loads(row) for row in output.read_bytes().splitlines()]
    assert saved[0]["type"] == "trace_start"
    assert saved[-1]["final_text"] == "report"
