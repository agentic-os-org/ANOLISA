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

"""Unit tests verifying load_grading_result() rejects duplicate trace_end events."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import report_evidence


def test_load_grading_result_rejects_second_trace_end(tmp_path: Path) -> None:
    trace = tmp_path / "T001_abc.jsonl"
    trace.write_text(
        "\n".join([
            json.dumps({"type": "trace_start", "task_id": "T001", "trace_id": "tr-1"}),
            json.dumps({"type": "trace_end", "trace_id": "tr-1", "final_text": "first"}),
            json.dumps({"type": "trace_end", "trace_id": "tr-1", "final_text": "second"}),
        ]) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(report_evidence.InvalidTrialEvidence, match="second trace_end"):
        report_evidence.load_grading_result(str(trace))
