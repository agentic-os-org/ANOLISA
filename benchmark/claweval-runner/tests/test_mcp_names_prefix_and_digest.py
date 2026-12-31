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

"""Prefix and digest helper validation for MCP server names."""

from __future__ import annotations

import hashlib

import pytest

from ce_runner import mcp_names


def test_validate_prefix_accepts_supported_prefixes() -> None:
    for prefix in ("ce-mock-", "ce-sb-", "a", "x_1-"):
        assert mcp_names._validate_prefix(prefix) == prefix


def test_validate_prefix_rejects_empty_and_non_string_values() -> None:
    for value in (None, 123, b"ce-", [], {}):
        with pytest.raises(ValueError, match="non-empty string"):
            mcp_names._validate_prefix(value)
    with pytest.raises(ValueError, match="non-empty string"):
        mcp_names._validate_prefix("")


def test_validate_prefix_rejects_long_prefixes() -> None:
    for length in (30, 31, 50):
        with pytest.raises(ValueError, match="leave room"):
            mcp_names._validate_prefix("a" * length)


def test_validate_prefix_rejects_unsafe_characters() -> None:
    for prefix in ("bad prefix", "ce.mock-", "ce/mock-", "ce-mock-\x00"):
        with pytest.raises(ValueError, match=r"\[A-Za-z0-9_-\]"):
            mcp_names._validate_prefix(prefix)


def test_mcp_server_key_rejects_bad_prefixes_directly() -> None:
    for prefix in ("", "a" * 30, "bad prefix", "ce.mock-"):
        with pytest.raises(ValueError):
            mcp_names._mcp_server_key(prefix, "T001")


def test_mcp_server_key_rejects_lone_surrogate_before_hashing() -> None:
    with pytest.raises(ValueError, match="lone surrogate"):
        mcp_names._mcp_server_key("ce-mock-", "bad\ud800")


def test_task_id_digest_matches_md5_prefix() -> None:
    task_id = "M084_v2.1-alpha"
    for length in (1, 8, 22, 24):
        expected = hashlib.md5(task_id.encode("utf-8")).hexdigest()[:length]
        assert mcp_names._task_id_digest(task_id, length) == expected


def test_task_id_digest_uses_utf8_for_non_ascii_text() -> None:
    task_id = "\u4efb\u52a1001"
    expected = hashlib.md5(task_id.encode("utf-8")).hexdigest()[:22]
    assert mcp_names._task_id_digest(task_id, 22) == expected


def test_existing_prefixes_still_produce_gateway_safe_keys() -> None:
    for task_id in ("T001", "T001.a", "M084_v2.1-alpha", "\u4efb\u52a1001"):
        for name in (mcp_names.mock_mcp_name(task_id), mcp_names.sandbox_mcp_name(task_id)):
            assert len(name) <= 30
            assert all(character.isalnum() or character in "_-" for character in name)


def test_prefix_validation_accepts_every_supported_character_class() -> None:
    for prefix in ("a", "A", "0", "_", "-", "ce-mock-", "ce-sb-", "p1_2-"):
        assert mcp_names._validate_prefix(prefix) == prefix


def test_prefix_validation_rejects_each_unsafe_character() -> None:
    for character in (" ", ".", "/", "@", "\x00", "\n", "\u4e2d"):
        with pytest.raises(ValueError, match=r"\[A-Za-z0-9_-\]"):
            mcp_names._validate_prefix("ce" + character + "mock-")


def test_prefix_validation_boundary_lengths() -> None:
    assert mcp_names._validate_prefix("a" * 29) == "a" * 29
    for length in (30, 31):
        with pytest.raises(ValueError, match="leave room"):
            mcp_names._validate_prefix("a" * length)


def test_mcp_server_key_with_safe_prefix_and_safe_short_id() -> None:
    for prefix, task_id in (("ce-mock-", "T001"), ("ce-sb-", "T002"), ("p-", "abc")):
        assert mcp_names._mcp_server_key(prefix, task_id) == prefix + task_id


def test_mcp_server_key_hashes_long_safe_id() -> None:
    task_id = "A" * 25
    key = mcp_names._mcp_server_key("ce-mock-", task_id)
    expected = "ce-mock-" + hashlib.md5(task_id.encode()).hexdigest()[:22]
    assert key == expected
    assert len(key) == 30


def test_mcp_server_key_rejects_non_string_task_id() -> None:
    for value in (None, 1, b"T001", ["T001"]):
        with pytest.raises(TypeError, match="task_id must be a string"):
            mcp_names._mcp_server_key("ce-mock-", value)  # type: ignore[arg-type]


def test_mcp_server_key_hashes_unsafe_short_id_with_remaining_length() -> None:
    for task_id in ("T001.a", "T001 demo", "\u4efb\u52a1001"):
        key = mcp_names._mcp_server_key("ce-mock-", task_id)
        assert len(key) == 30
        assert key == "ce-mock-" + hashlib.md5(task_id.encode("utf-8")).hexdigest()[:22]


def test_digest_length_zero_and_full_length() -> None:
    task_id = "T001.a"
    assert mcp_names._task_id_digest(task_id, 0) == ""
    assert mcp_names._task_id_digest(task_id, 32) == hashlib.md5(task_id.encode()).hexdigest()
