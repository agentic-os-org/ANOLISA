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

"""Persona normalization coverage for UserAgent task settings."""

from __future__ import annotations

from ce_runner.user_agent_config import UserAgentSettings, load_user_agent_settings


def test_valid_persona_strings_are_preserved() -> None:
    values = ("terse", "", "line one\nline two", "tab\tseparated", "\u4e2d\u6587\u4eba\u8bbe", "emoji \U0001f680")
    for value in values:
        settings = load_user_agent_settings({"user_agent": {"enabled": True, "persona": value}})
        assert settings.persona == value, repr(value)


def test_non_string_personas_fall_back_to_empty() -> None:
    for value in (None, 123, 1.5, True, False, ["terse"], {"name": "terse"}):
        settings = load_user_agent_settings({"user_agent": {"persona": value}})
        assert settings.persona == "", repr(value)


def test_nul_and_c0_control_characters_drop_persona() -> None:
    for character in ("\x00", "\x01", "\x08", "\x0b", "\x0c", "\x1b", "\x1f", "\x7f"):
        settings = load_user_agent_settings({"user_agent": {"persona": "bad" + character}})
        assert settings.persona == "", repr(character)


def test_c1_control_characters_drop_persona() -> None:
    for codepoint in (0x80, 0x85, 0x9F):
        settings = load_user_agent_settings({"user_agent": {"persona": "bad" + chr(codepoint)}})
        assert settings.persona == "", hex(codepoint)


def test_format_and_surrogate_characters_drop_persona() -> None:
    for character in ("\u200b", "\ufeff", "\ud800", "\udfff", "\u2028", "\u2029"):
        settings = load_user_agent_settings({"user_agent": {"persona": "bad" + character}})
        assert settings.persona == "", repr(character)


def test_control_character_at_any_position_drops_persona() -> None:
    for position in range(4):
        value = "abcd"[:position] + "\x00" + "abcd"[position:]
        settings = load_user_agent_settings({"user_agent": {"persona": value}})
        assert settings.persona == "", repr(value)


def test_invalid_persona_does_not_affect_enabled_or_max_rounds() -> None:
    settings = load_user_agent_settings({"user_agent": {"enabled": True, "persona": "bad\x00", "max_rounds": 3}})
    assert settings == UserAgentSettings(enabled=True, persona="", max_rounds=3)


def test_disabled_settings_still_normalize_invalid_persona() -> None:
    settings = load_user_agent_settings({"user_agent": {"enabled": False, "persona": "bad\ud800"}})
    assert settings.enabled is False
    assert settings.persona == ""


def test_non_mapping_user_agent_still_defaults() -> None:
    for value in (None, "persona", ["x"], True, 5):
        settings = load_user_agent_settings({"user_agent": value})
        assert settings == UserAgentSettings()


def test_tab_newline_and_carriage_return_are_allowed_in_persona() -> None:
    for value in ("a\tb", "a\nb", "a\r\nb", "\t\n\r"):
        settings = load_user_agent_settings({"user_agent": {"persona": value}})
        assert settings.persona == value, repr(value)


def test_each_forbidden_category_drops_persona() -> None:
    samples = (("\x00", "Cc"), ("\u200b", "Cf"), ("\ud800", "Cs"), ("\u2028", "Zl"), ("\u2029", "Zp"))
    for character, category in samples:
        for position in range(3):
            value = "ab"[:position] + character + "ab"[position:]
            settings = load_user_agent_settings({"user_agent": {"persona": value}})
            assert settings.persona == "", (category, position)


def test_persona_normalization_does_not_touch_other_sections() -> None:
    settings = load_user_agent_settings(
        {"user_agent": {"enabled": True, "persona": "ok", "max_rounds": 0}, "task_id": "T1"}
    )
    assert settings.enabled is True
    assert settings.persona == "ok"
    assert settings.max_rounds == 0


def test_persona_with_embedded_controls_in_middle_drops_entire_value() -> None:
    for value in ("left\x00right", "left\x1bright", "left\ud800right", "left\u2028right"):
        settings = load_user_agent_settings({"user_agent": {"persona": value}})
        assert settings.persona == "", repr(value)


def test_persona_preserves_ordinary_punctuation_and_unicode() -> None:
    for value in ("persona: careful, polite.", "caf\u00e9", "\u4eba\u8bbe", "a-b_c/d", "emoji \U0001f680"):
        settings = load_user_agent_settings({"user_agent": {"persona": value}})
        assert settings.persona == value, repr(value)


def test_persona_control_positions_cover_every_index() -> None:
    for character in ("\x00", "\x1b", "\u200b", "\ud800", "\u2028"):
        for position in range(4):
            value = "abcd"[:position] + character + "abcd"[position:]
            settings = load_user_agent_settings({"user_agent": {"persona": value}})
            assert settings.persona == "", (repr(character), position)


def test_allowed_whitespace_personas_survive_multiple_calls() -> None:
    for value in ("a\tb", "a\nb", "a\r\nb"):
        first = load_user_agent_settings({"user_agent": {"persona": value}})
        second = load_user_agent_settings({"user_agent": {"persona": first.persona}})
        assert first.persona == second.persona == value
