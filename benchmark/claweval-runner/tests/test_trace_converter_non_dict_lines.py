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

"""Unit tests verifying convert_session_to_trace() skips non-object JSON lines."""

from __future__ import annotations

import json
from pathlib import Path

from ce_runner.session_trace_converter import convert_session_to_trace


def test_convert_session_to_trace_skips_non_dict_json_lines(tmp_path: Path) -> None:
    task = {"task_id": "T001", "prompt": "hello"}

    session_file = tmp_path / "session.jsonl"
    session_file.write_text(
        "\n".join([
            "[1, 2, 3]",
            '"diagnostic string"',
            "42",
            json.dumps({
                "type": "message",
                "timestamp": "2026-12-29T00:00:00Z",
                "message": {"role": "user", "content": [{"type": "text", "text": "hello"}]},
            }),
            json.dumps({
                "type": "message",
                "timestamp": "2026-12-29T00:00:01Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
            }),
        ]) + "\n",
        encoding="utf-8",
    )

    out = tmp_path / "trace.jsonl"
    convert_session_to_trace(str(session_file), task, str(out))
    lines = [json.loads(l) for l in out.read_text(encoding="utf-8").splitlines() if l.strip()]
    trace_end = next(e for e in lines if e.get("type") == "trace_end")
    assert trace_end["final_text"] == "done"
