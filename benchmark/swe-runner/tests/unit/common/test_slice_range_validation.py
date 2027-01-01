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

"""Validation tests for the DatasetConfig slice_range field."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from swe_runner.common.models import DatasetConfig, parse_slice_range


def test_parse_slice_range_accepts_supported_forms() -> None:
    assert parse_slice_range("0:5") == (0, 5)
    assert parse_slice_range("10:") == (10, -1)
    assert parse_slice_range(":5") == (0, 5)
    assert parse_slice_range("-131:") == (-131, -1)


@pytest.mark.parametrize("value", ["0:abc", "1:2:3", "", "5", "a:b", "0: 5", "1:+", "1.5:2"])
def test_parse_slice_range_rejects_malformed_bounds(value: str) -> None:
    with pytest.raises(ValueError, match="slice_range"):
        parse_slice_range(value)


def test_dataset_config_rejects_malformed_slice_range() -> None:
    with pytest.raises(ValidationError) as excinfo:
        DatasetConfig(slice_range="0:abc")
    assert "slice_range" in str(excinfo.value)


def test_dataset_config_accepts_valid_slice_range_and_returns_tuple() -> None:
    config = DatasetConfig(slice_range="-131:")
    assert config.get_slice() == (-131, -1)
    assert DatasetConfig().get_slice() is None
