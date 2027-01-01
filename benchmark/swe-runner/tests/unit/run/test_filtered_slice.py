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

"""Bound the ID scan as well as the number of selected task objects."""

from __future__ import annotations

import sys
from collections.abc import Iterator

import pytest

from swe_runner.common.models import DatasetConfig
from swe_runner.run.dataset import _filter_positions


def test_stop_after_the_last_combined_match() -> None:
    def ids() -> Iterator[str]:
        yield from ["a-skip", "b", "a-2", "a-1", "a-2"]
        raise AssertionError("the next ID is outside the requested sample")

    config = DatasetConfig(instance_ids=["a-1", "a-2", "b"], filter_regex="^a-", slice_range="1:3")
    assert list(_filter_positions(ids(), 6, config)) == [3, 4]


@pytest.mark.parametrize("bounds", [":0", "2:2", "5:1", "10:20"])
def test_known_empty_windows_do_not_start_the_scan(bounds: str) -> None:
    ids = iter(["a"] * 10)
    assert not _filter_positions(ids, 10, DatasetConfig(filter_regex=".", slice_range=bounds))
    assert list(ids) == ["a"] * 10


@pytest.mark.parametrize(
    ("bounds", "expected"),
    [
        (":2", [0, 2]),
        ("1:", [2, 3]),
        ("1:-1", [2]),
        ("-2:", [2, 3]),
        (f"1:{sys.maxsize + 1}", [2, 3]),
        (f"{sys.maxsize + 1}:{sys.maxsize + 2}", []),
    ],
)
def test_filtered_positions_keep_python_slice_semantics(bounds: str, expected: list[int]) -> None:
    config = DatasetConfig(instance_ids=["a", "b"], slice_range=bounds)
    assert list(_filter_positions(["b", "c", "b", "a"], 4, config)) == expected
