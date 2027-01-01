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

import json

import pytest

from swe_runner.trace_extraction.analysis import analyze_trace_files


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"steps": True}, ""),
        ({"models": 42, "steps": 7}, ""),
        ({"model": "valid", "steps": True}, "valid"),
        ({"steps": [{"model": " "}, None, {"model": "b"}, {"model": "b"}, {"model": "a"}]}, "b;a"),
    ],
)
def test_model_metadata_keeps_trace_batch_readable(tmp_path, metadata, expected):
    folder = tmp_path / "case"
    folder.mkdir()
    for i, entry in enumerate([metadata, {"models": ["a", "b"], "model": "unused"}]):
        payload = {**entry, "total_input_tokens": 10 + 2 * i}
        (folder / f"trace{i}.json").write_text(json.dumps(payload), encoding="utf-8")

    rows, summaries = analyze_trace_files(tmp_path, include_metrics=True)

    assert [row["model"] for row in rows] == [expected, "a;b"]
    assert summaries[0]["execution_count"] == 2
    assert summaries[0]["avg_input_tokens"] == "11.00"
