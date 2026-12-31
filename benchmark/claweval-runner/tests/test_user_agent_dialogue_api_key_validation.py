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

"""API-key gating coverage for UserAgent dialogue selection."""

from __future__ import annotations

import pytest

from ce_runner import user_agent_config
from ce_runner.user_agent_config import UserAgentSettings, user_agent_dialogue_enabled


def test_plain_nonblank_api_keys_enable_dialogue() -> None:
    settings = UserAgentSettings(enabled=True)
    for key in ("k", "key", " sk-test ", "key-123"):
        assert user_agent_dialogue_enabled(settings, {"api_key": key}) is True, repr(key)


def test_blank_api_keys_disable_dialogue() -> None:
    settings = UserAgentSettings(enabled=True)
    for key in ("", " ", "   ", "\t", "\n", " \r\n "):
        assert user_agent_dialogue_enabled(settings, {"api_key": key}) is False, repr(key)


def test_missing_and_none_api_keys_disable_dialogue() -> None:
    settings = UserAgentSettings(enabled=True)
    for config in ({}, {"api_key": None}, None, "api-key", [], 3):
        assert user_agent_dialogue_enabled(settings, config) is False


def test_non_string_truthy_api_keys_disable_dialogue() -> None:
    settings = UserAgentSettings(enabled=True)
    for key in (1, True, ["key"], {"key": "value"}, b"key"):
        assert user_agent_dialogue_enabled(settings, {"api_key": key}) is False, repr(key)


def test_control_and_format_characters_disable_dialogue() -> None:
    settings = UserAgentSettings(enabled=True)
    for key in ("key\x00", "key\n", "key\t", "key\x7f", "key\u200b", "key\ufeff", "key\ud800", "key\u2028"):
        assert user_agent_dialogue_enabled(settings, {"api_key": key}) is False, repr(key)


def test_disabled_settings_ignore_api_key() -> None:
    for enabled in (False,):
        settings = UserAgentSettings(enabled=enabled)
        assert user_agent_dialogue_enabled(settings, {"api_key": "k"}) is False


def test_helpers_validate_persona_and_api_key_directly() -> None:
    assert user_agent_config._normalize_persona("ok") == "ok"
    assert user_agent_config._normalize_persona(None) == ""
    assert user_agent_config._valid_api_key("k") is True
    assert user_agent_config._valid_api_key("   ") is False
    assert user_agent_config._has_forbidden_persona_char("ok") is False
    assert user_agent_config._has_forbidden_persona_char("bad\x00") is True


def test_helper_valid_api_key_accepts_trimmed_keys() -> None:
    for key in ("k", " key ", "sk-test-123", " key-2 "):
        assert user_agent_config._valid_api_key(key) is True, repr(key)


def test_helper_valid_api_key_rejects_bad_shapes() -> None:
    for value in (None, 1, True, [], {}, b"k", "", "   ", "\t\n", "a\tb", "key\x00", "key\u200b", "key\ud800"):
        assert user_agent_config._valid_api_key(value) is False, repr(value)


def test_helper_forbidden_persona_char_scans_positions() -> None:
    for character in ("\x00", "\x1b", "\x7f", "\u0085", "\u200b", "\ud800", "\u2028"):
        for position in range(3):
            value = "ab"[:position] + character + "ab"[position:]
            assert user_agent_config._has_forbidden_persona_char(value) is True, (repr(character), position)


def test_helper_forbidden_persona_char_allows_plain_and_multiline_text() -> None:
    for value in ("ok", "line\nbreak", "tab\ttext", "\u4e2d\u6587", "\U0001f680"):
        assert user_agent_config._has_forbidden_persona_char(value) is False, repr(value)


def test_helper_normalize_persona_keeps_valid_text() -> None:
    for value in ("ok", "line\nbreak", "tab\ttext", "\u4e2d\u6587"):
        assert user_agent_config._normalize_persona(value) == value, repr(value)


def test_helper_normalize_persona_rejects_invalid_values() -> None:
    for value in (None, 1, True, [], "bad\x00", "bad\ud800", "bad\u200b"):
        assert user_agent_config._normalize_persona(value) == "", repr(value)


def test_api_key_padding_does_not_enable_dialogue_when_blank() -> None:
    for value in (" \t ", " \r\n ", "  \u00a0  "):
        assert user_agent_dialogue_enabled(UserAgentSettings(enabled=True), {"api_key": value}) is False


def test_api_key_with_leading_trailing_spaces_is_still_valid() -> None:
    for value in (" k ", "  sk-test  ", " key "):
        assert user_agent_dialogue_enabled(UserAgentSettings(enabled=True), {"api_key": value}) is True


def test_disabled_flag_with_invalid_key_returns_false() -> None:
    for value in ("k", "", None, 1, "key\x00"):
        assert user_agent_dialogue_enabled(UserAgentSettings(enabled=False), {"api_key": value}) is False


def test_mapping_without_api_key_returns_false_for_enabled() -> None:
    for config in ({}, {"base_url": "https://example.invalid"}, {"model_id": "m"}):
        assert user_agent_dialogue_enabled(UserAgentSettings(enabled=True), config) is False


def test_api_key_validation_covers_every_position() -> None:
    for character in ("\x00", "\x7f", "\u200b", "\ud800", "\u2028"):
        for position in range(3):
            value = "abc"[:position] + character + "abc"[position:]
            assert user_agent_dialogue_enabled(UserAgentSettings(enabled=True), {"api_key": value}) is False
