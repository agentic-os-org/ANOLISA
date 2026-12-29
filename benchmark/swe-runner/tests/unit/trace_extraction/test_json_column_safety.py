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

"""Regression tests for parse_json_column resource limits."""

from __future__ import annotations

import pytest

from swe_runner.trace_extraction.helpers import parse_json_column


@pytest.mark.parametrize(
    "raw",
    [
        "[" * 5000 + "]" * 5000,
        "[" + "9" * 5000 + "]",
        "[" + "[" * 3000 + "0" + "]" * 3000 + "]",
        "{not json",
        "",
        None,
    ],
)
def test_parse_json_column_returns_empty_on_bad_input(raw) -> None:
    assert parse_json_column(raw) == []


def test_parse_json_column_keeps_valid_arrays() -> None:
    assert parse_json_column('[1, {"a": 2}]') == [1, {"a": 2}]
    assert parse_json_column('{"a": 1}') == []
