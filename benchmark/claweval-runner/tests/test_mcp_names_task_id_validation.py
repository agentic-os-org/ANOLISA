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

"""Task-id validation and surrogate coverage for MCP server names."""

from __future__ import annotations

import hashlib

import pytest

from ce_runner import mcp_names
from ce_runner.mcp_names import mock_mcp_name, sandbox_mcp_name


def test_lone_high_surrogate_is_rejected_by_both_names() -> None:
    for func in (mock_mcp_name, sandbox_mcp_name):
        with pytest.raises(ValueError, match="lone surrogate"):
            func("bad\ud800")


def test_lone_low_surrogate_is_rejected_by_both_names() -> None:
    for func in (mock_mcp_name, sandbox_mcp_name):
        with pytest.raises(ValueError, match="lone surrogate"):
            func("bad\udfff")


def test_lone_surrogate_anywhere_in_task_id_is_rejected() -> None:
    for task_id in ("\ud800", "\udc00", "T001\ud800", "T001\udfffT002", "\ud83d\ud800"):
        with pytest.raises(ValueError, match="lone surrogate"):
            mock_mcp_name(task_id)


def test_non_surrogate_unsafe_task_ids_still_hash() -> None:
    for task_id in ("T001.a", "T001 demo", "\u4efb\u52a1001", "", " T001 ", "T001\x00"):
        expected = "ce-mock-" + hashlib.md5(task_id.encode("utf-8")).hexdigest()[:22]
        assert mock_mcp_name(task_id) == expected, repr(task_id)
        expected_sb = "ce-sb-" + hashlib.md5(task_id.encode("utf-8")).hexdigest()[:24]
        assert sandbox_mcp_name(task_id) == expected_sb, repr(task_id)


def test_valid_surrogate_pair_emoji_hashes_without_crash() -> None:
    task_id = "T001\U0001f680"
    assert mock_mcp_name(task_id) == "ce-mock-" + hashlib.md5(task_id.encode()).hexdigest()[:22]
    assert sandbox_mcp_name(task_id) == "ce-sb-" + hashlib.md5(task_id.encode()).hexdigest()[:24]


def test_non_string_task_ids_keep_existing_type_error() -> None:
    for value in (None, 123, b"T001", ["T001"]):
        for func in (mock_mcp_name, sandbox_mcp_name):
            with pytest.raises(TypeError, match="task_id must be a string"):
                func(value)  # type: ignore[arg-type]


def test_safe_task_ids_still_keep_readable_keys() -> None:
    for task_id in ("T001", "T002_demo", "M084_v2-1-alpha", "T001zh_email_triage"):
        assert mock_mcp_name(task_id) == f"ce-mock-{task_id}"
        assert sandbox_mcp_name(task_id) == f"ce-sb-{task_id}"


def test_helpers_validate_task_ids_directly() -> None:
    assert mcp_names._validate_task_id("T001") == "T001"
    assert mcp_names._has_lone_surrogate("plain") is False
    assert mcp_names._has_lone_surrogate("bad\ud800") is True
    with pytest.raises(ValueError, match="lone surrogate"):
        mcp_names._validate_task_id("bad\udfff")
    with pytest.raises(TypeError, match="task_id must be a string"):
        mcp_names._validate_task_id(123)


def test_lone_surrogate_positions_are_all_rejected() -> None:
    for character in ("\ud800", "\udbff", "\udc00", "\udfff"):
        for position in range(4):
            task_id = "abcd"[:position] + character + "abcd"[position:]
            with pytest.raises(ValueError, match="lone surrogate"):
                mock_mcp_name(task_id)


def test_non_surrogate_control_characters_still_hash_safely() -> None:
    for task_id in ("T001\n", "T001\tT002", "T001\x1b", "T001\x7f", "T001\x85"):
        key = mock_mcp_name(task_id)
        assert len(key) <= 30
        assert key == "ce-mock-" + hashlib.md5(task_id.encode()).hexdigest()[:22]


def test_hash_fallback_is_deterministic_and_prefix_scoped() -> None:
    task_id = "M084_v2.1-alpha"
    assert mock_mcp_name(task_id) == mock_mcp_name(task_id)
    assert sandbox_mcp_name(task_id) == sandbox_mcp_name(task_id)
    assert mock_mcp_name(task_id) != sandbox_mcp_name(task_id)


def test_length_boundary_remains_readable_only_for_safe_ids() -> None:
    assert mock_mcp_name("A" * 22) == "ce-mock-" + "A" * 22
    assert sandbox_mcp_name("A" * 24) == "ce-sb-" + "A" * 24
    assert mock_mcp_name("A" * 23).startswith("ce-mock-")
    assert len(mock_mcp_name("A" * 23)) == 30
    assert len(sandbox_mcp_name("A" * 25)) == 30


def test_each_surrogate_range_boundary_is_rejected() -> None:
    for codepoint in (0xD800, 0xD801, 0xDBFF, 0xDC00, 0xDC01, 0xDFFF):
        with pytest.raises(ValueError, match="lone surrogate"):
            mock_mcp_name("T" + chr(codepoint))


def test_surrogate_pair_boundary_values_hash() -> None:
    for task_id in ("T\U00010000", "T\U0010ffff"):
        expected = "ce-mock-" + hashlib.md5(task_id.encode()).hexdigest()[:22]
        assert mock_mcp_name(task_id) == expected


def test_unicode_task_ids_hash_with_utf8_bytes() -> None:
    for task_id in ("\u4efb\u52a1001", "caf\u00e9", "\u00fcml\u00e4ut"):
        expected = "ce-mock-" + hashlib.md5(task_id.encode("utf-8")).hexdigest()[:22]
        assert mock_mcp_name(task_id) == expected
