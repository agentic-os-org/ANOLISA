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

"""Final answers retain the visible text from the last nonempty response."""

import json
from pathlib import Path

import pytest

from ce_runner.session_trace_converter import convert_session_to_trace


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        (
            [
                [{"type": "text", "text": "Earlier answer"}],
                [
                    {"type": "text", "text": "  Finding A"},
                    {"type": "thinking", "thinking": "private reasoning"},
                    {"type": "text", "text": "Finding B  "},
                ],
            ],
            "Finding A\nFinding B",
        ),
        (
            [
                [{"type": "text", "text": "Final answer"}],
                [{"type": "thinking", "thinking": "not an answer"}],
                [{"type": "text", "text": "  \n "}],
            ],
            "Final answer",
        ),
        (
            [[{"type": "text", "text": "first"}, {"type": "text", "text": ""},
              {"type": "text", "text": "third"}]],
            "first\n\nthird",
        ),
        ([[{"type": "thinking", "thinking": "not an answer"}]], ""),
        ([[{"type": "text", "text": " single response \n"}]], "single response"),
    ],
)
def test_final_text_uses_all_visible_blocks_of_last_nonempty_response(
    tmp_path: Path, messages: list[list[dict[str, str]]], expected: str
) -> None:
    session_path = tmp_path / "session.jsonl"
    output_path = tmp_path / "trace.jsonl"
    events = [
        {"type": "message", "message": {"role": "assistant", "content": content}}
        for content in messages
    ]
    session_path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")

    convert_session_to_trace(
        str(session_path), {"task_id": "T001", "tools": [], "services": []},
        str(output_path), preloaded_audit_data={},
    )

    trace = [json.loads(line) for line in output_path.read_text(encoding="utf-8").splitlines()]
    assert trace[-1]["type"] == "trace_end"
    assert trace[-1]["final_text"] == expected
