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

"""Regression tests for OpenClaw manifest path-field control validation."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from swe_runner.agents.openclaw import input_manifest as openclaw_manifest
from swe_runner.agents.openclaw.artifacts import OpenClawArtifacts, resolve_optional_path
from swe_runner.agents.openclaw.input_manifest import collect_openclaw_input_manifest

_ALL_CONTROL_METADATA = {
    "openclaw_profile": "\x01",
    "openclaw_injection_mode": "\u200b",
    "openclaw_profile_dir": "dir\t",
    "openclaw_config_path": "cfg\ufeff",
    "openclaw_workspace_root": "ws\u202e",
    "openclaw_agents_path": "agents\u2028",
}


def _prepared(
    tmp_path: Path,
    agent_name: str = "openclaw",
    metadata: dict[str, str] | None = None,
) -> SimpleNamespace:
    settings = SimpleNamespace(agent=SimpleNamespace(name=agent_name))
    return SimpleNamespace(settings=settings, metadata=metadata or {})


def _spy_resolver(monkeypatch) -> list[object]:
    calls: list[object] = []
    real = openclaw_manifest.resolve_optional_path
    monkeypatch.setattr(openclaw_manifest, "resolve_optional_path", lambda value: calls.append(value) or real(value))
    return calls


def _spy_records(monkeypatch) -> list[object]:
    seen: list[object] = []
    monkeypatch.setattr(openclaw_manifest, "file_record", lambda value: seen.append(value) or {"path": None, "exists": False})
    monkeypatch.setattr(openclaw_manifest, "directory_tree_record", lambda value: seen.append(value) or {"path": None, "exists": False})
    monkeypatch.setattr(openclaw_manifest, "redacted_json_file", lambda value: seen.append(value))
    return seen


def test_normalize_path_rejects_control_categories() -> None:
    for bad in ("  profile-dir\t", "dir\n", "dir\x85", "dir\u200b", "dir\ufeff", "dir\u202e", "dir\u2028"):
        assert openclaw_manifest._normalize_path(bad) is None, repr(bad)


def test_normalize_path_keeps_valid_spaced_and_blank_values(tmp_path: Path) -> None:
    target = tmp_path / "profile-dir"
    assert openclaw_manifest._normalize_path(f"  {target}  ") == target
    for blank in (None, "", "   ", 42):
        assert openclaw_manifest._normalize_path(blank) is None  # type: ignore[arg-type]


def test_normalize_fields_rejects_forbidden_text_and_paths() -> None:
    artifacts = OpenClawArtifacts.from_metadata(_ALL_CONTROL_METADATA)
    assert openclaw_manifest._normalize_fields(artifacts) == (None,) * 6


def test_openclaw_profile_dir_format_controls_resolve_to_none(tmp_path: Path) -> None:
    for bad in ("dir\u200b", "dir\ufeff"):
        prepared = _prepared(tmp_path, metadata={"openclaw_profile_dir": bad})
        collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
        assert collected.files["openclaw_profile_dir"] == {"path": None, "exists": False}, repr(bad)


def test_openclaw_config_path_bidi_resolves_to_none(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path, metadata={"openclaw_config_path": "cfg\u202e"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.files["openclaw_config"] == {"path": None, "exists": False}
    assert collected.sections["openclaw"]["config_path"] is None


def test_openclaw_separator_paths_resolve_to_none(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path, metadata={"openclaw_workspace_root": "ws\u2028"})
    assert collect_openclaw_input_manifest(prepared, prepared.metadata).sections["openclaw"]["workspace_root"] is None
    prepared = _prepared(tmp_path, metadata={"openclaw_agents_path": "agents\u2029"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.files["openclaw_agents"] == {"path": None, "exists": False}


def test_openclaw_trailing_tab_path_none_without_resolver_call(tmp_path: Path, monkeypatch) -> None:
    calls = _spy_resolver(monkeypatch)
    prepared = _prepared(tmp_path, metadata={"openclaw_profile_dir": "  profile-dir\t"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.files["openclaw_profile_dir"] == {"path": None, "exists": False}
    assert calls == []


def test_openclaw_newline_path_none_without_resolver_call(tmp_path: Path, monkeypatch) -> None:
    calls = _spy_resolver(monkeypatch)
    prepared = _prepared(tmp_path, metadata={"openclaw_config_path": "cfg\n"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.files["openclaw_config"] == {"path": None, "exists": False}
    assert calls == []


def test_openclaw_c1_path_none_without_resolver_call(tmp_path: Path, monkeypatch) -> None:
    calls = _spy_resolver(monkeypatch)
    prepared = _prepared(tmp_path, metadata={"openclaw_agents_path": "agents\x85"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.files["openclaw_agents"] == {"path": None, "exists": False}
    assert calls == []


def test_openclaw_cf_path_none_without_resolver_call(tmp_path: Path, monkeypatch) -> None:
    calls = _spy_resolver(monkeypatch)
    prepared = _prepared(tmp_path, metadata={"openclaw_workspace_root": "ws\u202e"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.sections["openclaw"]["workspace_root"] is None
    assert calls == []


def test_openclaw_control_paths_never_reach_record_helpers(tmp_path: Path, monkeypatch) -> None:
    seen = _spy_records(monkeypatch)
    metadata = {
        "openclaw_profile_dir": "dir\u200b",
        "openclaw_config_path": "cfg\ufeff",
        "openclaw_agents_path": "agents\u202e",
    }
    prepared = _prepared(tmp_path, metadata=metadata)
    collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert seen == [None, None, None, None]


def test_openclaw_all_control_only_fields_yield_none_section_and_records(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path, metadata=_ALL_CONTROL_METADATA)
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    section = collected.sections["openclaw"]
    keys = ("profile", "profile_dir", "config_path", "workspace_root", "injection_mode", "config_redacted")
    assert [section[key] for key in keys] == [None] * 6
    for key in ("openclaw_agents", "openclaw_config", "openclaw_profile_dir"):
        assert collected.files[key] == {"path": None, "exists": False}


def test_openclaw_valid_spaced_path_and_profile_preserved_with_control_sibling(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    (profile_dir / "openclaw.json").write_text("{}", encoding="utf-8")
    metadata = {
        "openclaw_profile": "  swebench-case-1  ",
        "openclaw_profile_dir": f"  {profile_dir}  ",
        "openclaw_injection_mode": "skill\n",
    }
    prepared = _prepared(tmp_path, metadata=metadata)
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.sections["openclaw"]["profile"] == "swebench-case-1"
    assert collected.sections["openclaw"]["injection_mode"] is None
    assert collected.files["openclaw_profile_dir"]["path"] == str(profile_dir)
    assert collected.files["openclaw_profile_dir"]["file_count"] == 1


def test_openclaw_config_redacted_skips_cf_control_path(tmp_path: Path) -> None:
    config = tmp_path / "cfg\ufeff.json"
    config.write_text('{"apiKey": "secret"}', encoding="utf-8")
    prepared = _prepared(tmp_path, metadata={"openclaw_config_path": str(config)})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.files["openclaw_config"] == {"path": None, "exists": False}
    assert collected.sections["openclaw"]["config_path"] is None
    assert collected.sections["openclaw"]["config_redacted"] is None


def test_non_openclaw_control_only_profile_dir_emits_no_section(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path, agent_name="cosh", metadata={"openclaw_profile_dir": "dir\u200b"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.sections == {}
    assert collected.files == {}


def test_non_openclaw_control_only_config_path_emits_no_section(tmp_path: Path) -> None:
    prepared = _prepared(tmp_path, agent_name="cosh", metadata={"openclaw_config_path": "cfg\ufeff"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.sections == {}
    assert collected.files == {}


def test_non_openclaw_control_only_root_and_agents_paths_emit_no_section(tmp_path: Path) -> None:
    for field, bad in (("openclaw_workspace_root", "ws\u202e"), ("openclaw_agents_path", "agents\u2028")):
        prepared = _prepared(tmp_path, agent_name="cosh", metadata={field: bad})
        collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
        assert collected.sections == {}
        assert collected.files == {}


def test_openclaw_blank_and_nul_paths_still_resolve_none(tmp_path: Path) -> None:
    metadata = {
        "openclaw_profile": "\x01",
        "openclaw_profile_dir": "   ",
        "openclaw_config_path": "bad\x00config.json",
        "openclaw_agents_path": "",
    }
    prepared = _prepared(tmp_path, metadata=metadata)
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.files["openclaw_config"] == {"path": None, "exists": False}
    assert collected.files["openclaw_agents"] == {"path": None, "exists": False}
    assert collected.sections["openclaw"]["profile"] is None


def test_resolve_optional_path_trailing_tab_reproducer_still_none() -> None:
    assert resolve_optional_path("  profile-dir\t") is None
    assert openclaw_manifest._normalize_path("  profile-dir\t") is None
