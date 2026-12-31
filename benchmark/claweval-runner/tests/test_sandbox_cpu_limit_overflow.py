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

"""Unit tests for finite-float overflow handling in _validate_cpu_limit()."""

from __future__ import annotations

import pytest

from ce_runner.sandbox_helpers import _validate_cpu_limit


@pytest.mark.parametrize("huge", [1e300, 1e308, float("1.7e308")])
def test_validate_cpu_limit_rejects_float_overflow_with_value_error(huge: float) -> None:
    with pytest.raises(ValueError, match="overflows"):
        _validate_cpu_limit(huge)


def test_validate_cpu_limit_accepts_normal_values() -> None:
    assert _validate_cpu_limit(2) == 2_000_000_000
    assert _validate_cpu_limit(0.5) == 500_000_000
