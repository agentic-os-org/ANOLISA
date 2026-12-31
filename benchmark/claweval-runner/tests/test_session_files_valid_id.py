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

"""Unit tests for session_files.valid_session_id()."""

from __future__ import annotations

import pytest

from ce_runner.session_files import valid_session_id


@pytest.mark.parametrize(
    "bad_id",
    [".", "..", "a<b", "a>b", 'a"b', "a|b", "a?b", "a*b", "a/b", "a\\b", "a:b"],
)
def test_valid_session_id_rejects_dot_and_windows_invalid_chars(bad_id: str) -> None:
    assert valid_session_id(bad_id) is False


@pytest.mark.parametrize(
    "device",
    ["CON", "prn", "AuX", "nul", "com1", "COM9", "lpt1", "LpT9"],
)
@pytest.mark.parametrize("suffix", ["", ".turn.1", " .log"])
def test_session_id_cannot_name_a_device(device: str, suffix: str) -> None:
    assert not valid_session_id(device + suffix)


@pytest.mark.parametrize(
    "good_id",
    ["claweval-T001-1700000000", "session_abc.1", "nul1", "console", "com10", "a.nul"],
)
def test_valid_session_id_accepts_safe_ids(good_id: str) -> None:
    assert valid_session_id(good_id) is True
