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

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("trace_field", "expected"),
    [
        ("T001_foo.jsonlbar.jsonl", "foo.jsonlbar"),
        ("traces/T001_abc.jsonl_1.jsonl", "1"),
        ("T001_8a61ea06.jsonl", "8a61ea06"),
    ],
)
def test_extract_trial_hash_strips_only_trailing_jsonl(
    monkeypatch: pytest.MonkeyPatch, trace_field: str, expected: str
) -> None:
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location(
        "report_formatting_trial_hash", scripts / "report_formatting.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.extract_trial_hash(trace_field) == expected
