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

"""BOM handling for saved evaluation reports and Docker config."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from swe_runner.evaluation import service


def test_read_saved_json_accepts_bom_prefixed_report(tmp_path: Path) -> None:
    path = tmp_path / "run.json"
    payload = {"run_id": "r1", "dataset": {"name": "swe"}}
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))
    assert service._read_saved_json(path, "bad report") == payload


def test_read_saved_json_still_rejects_malformed_bom_report(tmp_path: Path) -> None:
    path = tmp_path / "run.json"
    path.write_bytes(b"\xef\xbb\xbf{not json")
    with pytest.raises(service.PredictionInputError, match="bad report"):
        service._read_saved_json(path, "bad report")
