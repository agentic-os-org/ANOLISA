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

"""Regression tests for OpenClaw input manifest control-text handling."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from swe_runner.agents.openclaw.input_manifest import (
    _normalize_text,
    collect_openclaw_input_manifest,
)


def _prepared(
    tmp_path: Path,
    agent_name: str = "cosh",
    metadata: dict[str, str] | None = None,
) -> SimpleNamespace:
    settings = SimpleNamespace(agent=SimpleNamespace(name=agent_name))
    return SimpleNamespace(settings=settings, metadata=metadata or {})


def test_normalize_text_rejects_newline_and_carriage_return() -> None:
    for bad in ("prof\nile", "profile\n", "\nprofile", "prof\rfile", "profile\r"):
        assert _normalize_text(bad) is None, repr(bad)


def test_normalize_text_rejects_tab_before_stripping() -> None:
    for bad in ("  prof-1\t", "\tprof-1", "prof\tile"):
        assert _normalize_text(bad) is None, repr(bad)


def test_normalize_text_rejects_ascii_controls() -> None:
    for bad in ("prof\x1bile", "prof\x7file", "a\x85b", "a\x9fb", "\x80profile"):
        assert _normalize_text(bad) is None, repr(bad)


def test_normalize_text_rejects_vertical_tab_and_form_feed() -> None:
    for bad in ("\x0bprofile", "\x0cprofile", "prof\x0bile"):
        assert _normalize_text(bad) is None, repr(bad)


def test_normalize_text_rejects_zero_width_space() -> None:
    for bad in ("a\u200bb", "\u200b"):
        assert _normalize_text(bad) is None, repr(bad)


def test_normalize_text_rejects_bom_and_bidi_controls() -> None:
    for bad in ("a\ufeffb", "a\u202eb", "a\u202db", "a\u2066b"):
        assert _normalize_text(bad) is None, repr(bad)


def test_normalize_text_rejects_line_and_paragraph_separators() -> None:
    for bad in ("a\u2028b", "a\u2029b"):
        assert _normalize_text(bad) is None, repr(bad)


def test_normalize_text_rejects_nul_blank_and_non_strings() -> None:
    for bad in ("a\x00b", "", "   ", None, 42):
        assert _normalize_text(bad) is None  # type: ignore[arg-type]


def test_normalize_text_strips_spaces_but_rejects_control_padding() -> None:
    assert _normalize_text("  prof-1  ") == "prof-1"
    assert _normalize_text("中文 profile") == "中文 profile"
    assert _normalize_text("  prof-1\t") is None


def test_non_openclaw_control_only_profile_emits_no_section_or_files(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path, metadata={"openclaw_profile": "\x01"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.sections == {}
    assert collected.files == {}


def test_non_openclaw_control_only_injection_mode_emits_no_section(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path, metadata={"openclaw_injection_mode": "\x1b"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.sections == {}
    assert collected.files == {}


def test_non_openclaw_control_only_profile_and_mode_emit_no_section(tmp_path: Path) -> None:
    metadata = {"openclaw_profile": "\x0bprofile", "openclaw_injection_mode": "\u200b"}
    prepared = _prepared(tmp_path, metadata=metadata)
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.sections == {}
    assert collected.files == {}


def test_non_openclaw_zwsp_only_profile_emits_no_section(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path, metadata={"openclaw_profile": "\u200b"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.sections == {}
    assert collected.files == {}


def test_non_openclaw_mixed_metadata_keeps_valid_text_and_drops_control(tmp_path: Path) -> None:
    metadata = {"openclaw_profile": "valid-profile", "openclaw_injection_mode": "bad\nmode"}
    prepared = _prepared(tmp_path, metadata=metadata)
    section = collect_openclaw_input_manifest(prepared, prepared.metadata).sections["openclaw"]
    assert section["profile"] == "valid-profile"
    assert section["injection_mode"] is None


def test_non_openclaw_valid_profile_strips_spaces_only(tmp_path: Path) -> None:
    metadata = {"openclaw_profile": "  valid-profile  ", "openclaw_injection_mode": "bad\u202e"}
    prepared = _prepared(tmp_path, metadata=metadata)
    section = collect_openclaw_input_manifest(prepared, prepared.metadata).sections["openclaw"]
    assert section["profile"] == "valid-profile"
    assert section["injection_mode"] is None


def test_openclaw_agent_keeps_section_when_profile_has_controls(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path, agent_name="openclaw", metadata={"openclaw_profile": "prof\nile"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.sections["openclaw"]["profile"] is None


def test_openclaw_agent_clears_trailing_tab_profile(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path, agent_name="openclaw", metadata={"openclaw_profile": "prof-1\t"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.sections["openclaw"]["profile"] is None


def test_openclaw_agent_clears_c1_and_bidi_profile(tmp_path: Path) -> None:
    for bad in ("a\x85b", "a\u202eb", "a\u2028b"):
        prepared = _prepared(tmp_path, agent_name="openclaw", metadata={"openclaw_profile": bad})
        collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
        assert collected.sections["openclaw"]["profile"] is None, repr(bad)


def test_openclaw_agent_clears_control_injection_mode(tmp_path: Path) -> None:
    for bad in ("skill\n", "skill\u200b", "skill\t"):
        prepared = _prepared(tmp_path, agent_name="openclaw", metadata={"openclaw_injection_mode": bad})
        collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
        assert collected.sections["openclaw"]["injection_mode"] is None, repr(bad)


def test_collector_does_not_mutate_input_metadata(tmp_path: Path) -> None:
    raw = {"openclaw_profile": "prof\nile", "openclaw_injection_mode": "bad\x01"}
    prepared = _prepared(tmp_path, agent_name="openclaw", metadata=raw)
    collected = collect_openclaw_input_manifest(prepared, raw)
    assert raw == {"openclaw_profile": "prof\nile", "openclaw_injection_mode": "bad\x01"}
    assert collected.sections["openclaw"]["profile"] is None
