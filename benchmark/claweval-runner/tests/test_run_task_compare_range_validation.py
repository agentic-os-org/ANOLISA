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

"""Regression tests for --range validation in run_task_compare.py."""

from __future__ import annotations

import pytest

from scripts import run_task_compare


@pytest.mark.parametrize("value", ["1-10", "1-10:2", "5-5", "3-100:7"])
def test_validate_range_selector_accepts_documented_forms(value: str) -> None:
    assert run_task_compare._validate_range_selector(value) == value


@pytest.mark.parametrize(
    "value",
    ["0:abc", "abc", "5-3", "0-10", "1-10:0", "1-10:", ":1-10", "1-10:", "1-10-2", " 1-10"],
)
def test_validate_range_selector_rejects_malformed_forms(value: str) -> None:
    with pytest.raises(ValueError, match="--range"):
        run_task_compare._validate_range_selector(value)


def test_batch_selectors_reject_malformed_range() -> None:
    with pytest.raises(ValueError, match="--range"):
        run_task_compare._validate_batch_selectors([], range_str="0:abc")
