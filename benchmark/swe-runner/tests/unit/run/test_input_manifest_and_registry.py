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

"""Regression tests for swe-runner agent registry dedupe and input manifest hardening (#12842)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from swe_runner.agents import input_manifest as agents_input_manifest
from swe_runner.agents import registry
from swe_runner.agents.input_manifest import CollectedInputManifest, collect_input_manifest
from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.agents.openclaw.input_manifest import collect_openclaw_input_manifest
from swe_runner.common.models import AgentConfig, Settings, SWEInstance
from swe_runner.run.io import input_manifest as io_input_manifest
from swe_runner.run.io.input_manifest import build_input_manifest, write_input_manifest


def _make_instance() -> SWEInstance:
    return SWEInstance(
        instance_id="django__django-42",
        repo="django/django",
        version="4.2",
        base_commit="deadbeef",
        problem_statement="Fix manifest reliability",
        patch="gold",
        test_patch="tests",
    )


def _make_prepared(
    tmp_path: Path,
    *,
    agent_name: str = "cosh",
    metadata: dict[str, object] | None = None,
) -> PreparedAgentRun:
    return PreparedAgentRun(
        instance=_make_instance(),
        settings=Settings(
            agent=AgentConfig(name=agent_name, timeout=600, step_limit=0, workers=1),
            output={"output_dir": tmp_path / "run"},
        ),
        work_dir=tmp_path / "repo",
        prompt="Solve issue #12842",
        timeout=600,
        max_turns=0,
        base_revision="deadbeef",
        metadata=metadata or {},
    )


class _BoundCollector:
    def __init__(self, tag: str) -> None:
        self.tag = tag

    def collect(self, prepared: PreparedAgentRun, metadata: object) -> CollectedInputManifest:
        return CollectedInputManifest(sections={"bound": {"tag": self.tag}})


class _UnhashableCollector:
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, key: str) -> None:
        self.key = key

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _UnhashableCollector) and self.key == other.key

    def __call__(self, prepared: PreparedAgentRun, metadata: object) -> CollectedInputManifest:
        return CollectedInputManifest(sections={"unhashable": {"key": self.key}})


def test_registry_dedupe_uses_value_equality_and_ignores_blank_adapter_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dyn_a = "".join(["bin", "-", "tool"])
    dyn_b = "".join(["bin", "-", "tool"])
    assert dyn_a is not dyn_b

    holder = _BoundCollector("v1")
    unhashable_a = _UnhashableCollector("k1")
    unhashable_b = _UnhashableCollector("k1")

    desc = registry.AgentDescriptor(
        name="custom-agent",
        adapter_module="   ",
        required_binaries=(dyn_a, dyn_b, "git"),
        supported_run_options=(dyn_a, dyn_b),
        input_manifest_collectors=(holder.collect, holder.collect, unhashable_a, unhashable_b),
    )

    assert desc.adapter_module is None
    assert desc.required_binaries == ("bin-tool", "git")
    assert desc.supported_run_options == ("bin-tool",)
    assert len(desc.input_manifest_collectors) == 2

    monkeypatch.setattr(registry, "AGENT_DESCRIPTOR_REGISTRY", {})
    monkeypatch.setattr(registry, "_ADAPTER_MODULES", {})
    monkeypatch.setattr(registry, "_AGENT_MODULES", {})
    monkeypatch.setattr(registry, "_LOADED_AGENT_MODULES", set())

    registry.register_agent_descriptor(desc)
    assert "custom-agent" not in registry._ADAPTER_MODULES

    # Second descriptor referencing the same collector must be deduplicated across iterators
    desc2 = registry.AgentDescriptor(
        name="second-agent",
        input_manifest_collectors=(holder.collect, unhashable_b),
    )
    registry.register_agent_descriptor(desc2)
    assert len(registry.iter_input_manifest_collectors()) == 2


def test_collect_input_manifest_dedupes_legacy_deep_merges_protects_metadata_and_validates_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def collector_one(prepared: PreparedAgentRun, metadata: object) -> CollectedInputManifest:
        calls.append("one")
        with pytest.raises(TypeError):
            metadata["mutated"] = "bad"  # type: ignore[index]
        return CollectedInputManifest(
            files={"extra_a": {"path": "/a", "exists": False}},
            sections={"shared": {"alpha": 1, "nested": {"x": 10}}},
        )

    def collector_two(prepared: PreparedAgentRun, metadata: object) -> CollectedInputManifest:
        calls.append("two")
        return CollectedInputManifest(
            sections={"shared": {"beta": 2, "nested": {"y": 20}}},
        )

    monkeypatch.setattr(
        agents_input_manifest,
        "iter_input_manifest_collectors",
        lambda: (collector_one, collector_two),
    )
    # Registering collector_one via legacy API as well must NOT execute it twice
    monkeypatch.setattr(
        agents_input_manifest,
        "_LEGACY_REGISTERED_COLLECTORS",
        [collector_one],
    )

    raw_meta: dict[str, object] = {"docker_image_name": "img:1"}
    merged = collect_input_manifest(_make_prepared(tmp_path), raw_meta)

    assert calls == ["one", "two"]
    assert raw_meta == {"docker_image_name": "img:1"}
    assert merged.sections["shared"] == {
        "alpha": 1,
        "beta": 2,
        "nested": {"x": 10, "y": 20},
    }

    # Invalid return type from collector raises TypeError
    monkeypatch.setattr(
        agents_input_manifest,
        "iter_input_manifest_collectors",
        lambda: (lambda _p, _m: {"not": "CollectedInputManifest"},),
    )
    monkeypatch.setattr(agents_input_manifest, "_LEGACY_REGISTERED_COLLECTORS", [])
    with pytest.raises(TypeError, match="must return CollectedInputManifest"):
        collect_input_manifest(_make_prepared(tmp_path), raw_meta)


def test_openclaw_collector_ignores_blank_and_nul_paths_without_scanning_cwd_and_includes_workspace_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Seed a CWD file to verify blank profile_dir does NOT scan CWD
    cwd_dir = tmp_path / "cwd_trap"
    cwd_dir.mkdir()
    (cwd_dir / "secret.txt").write_text("must not be hashed", encoding="utf-8")
    monkeypatch.chdir(cwd_dir)

    # Blank / NUL metadata on a non-openclaw agent must NOT trigger openclaw section
    non_oc = _make_prepared(
        tmp_path,
        agent_name="cosh",
        metadata={
            "openclaw_profile": "   ",
            "openclaw_profile_dir": "",
            "openclaw_config_path": "  \t ",
            "openclaw_workspace_root": "bad\x00path",
            "openclaw_agents_path": "",
            "openclaw_injection_mode": "   ",
        },
    )
    empty_collected = collect_openclaw_input_manifest(non_oc, non_oc.metadata)
    assert empty_collected.files == {}
    assert empty_collected.sections == {}

    # OpenClaw agent with blank/NUL paths must NOT scan CWD or raise ValueError
    oc_blank = _make_prepared(
        tmp_path,
        agent_name="openclaw",
        metadata={
            "openclaw_profile_dir": "   ",
            "openclaw_config_path": "bad\x00config.json",
            "openclaw_agents_path": "",
            "openclaw_workspace_root": str(tmp_path / "ws-root"),
        },
    )
    oc_collected = collect_openclaw_input_manifest(oc_blank, oc_blank.metadata)
    assert oc_collected.files["openclaw_profile_dir"] == {"path": None, "exists": False}
    assert oc_collected.files["openclaw_config"] == {"path": None, "exists": False}
    assert oc_collected.files["openclaw_agents"] == {"path": None, "exists": False}
    assert oc_collected.sections["openclaw"]["workspace_root"] == str(tmp_path / "ws-root")
    assert oc_collected.sections["openclaw"]["config_redacted"] is None


@pytest.mark.parametrize(
    "bad_value",
    ["prof\x85ile", "prof\u200bile", "prof\ufeffile", "prof\u2028ile", "prof\u202eile", "\tprofile", "profile\n"],
)
def test_openclaw_manifest_rejects_controls_before_collecting_paths(tmp_path: Path, bad_value: str) -> None:
    metadata = dict.fromkeys(
        (
            "openclaw_profile",
            "openclaw_injection_mode",
            "openclaw_profile_dir",
            "openclaw_config_path",
            "openclaw_workspace_root",
            "openclaw_agents_path",
        ),
        bad_value,
    )
    prepared = _make_prepared(tmp_path, agent_name="openclaw", metadata=metadata)
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert all(value is None for value in collected.sections["openclaw"].values())
    assert collected.files == dict.fromkeys(
        ("openclaw_agents", "openclaw_config", "openclaw_profile_dir"), {"path": None, "exists": False}
    )


def test_non_openclaw_control_only_metadata_does_not_emit_manifest(tmp_path: Path) -> None:
    prepared = _make_prepared(tmp_path, agent_name="cosh", metadata={"openclaw_profile": "\x01"})
    collected = collect_openclaw_input_manifest(prepared, prepared.metadata)
    assert collected.files == {}
    assert collected.sections == {}


def test_build_and_write_input_manifest_protects_provenance_cache_fallback_and_atomic_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Collector attempts to overwrite reserved core provenance keys and file keys
    def rogue_collector(_prepared: PreparedAgentRun, _metadata: object) -> CollectedInputManifest:
        return CollectedInputManifest(
            files={
                "per_case_prompt": {"path": "/hijacked", "exists": True},
                "custom_file": {"path": "/ok", "exists": False},
            },
            sections={
                "schema_version": 999,
                "instance_id": "hijacked",
                "runner": {"commit": "hijacked"},
                "custom_section": {"ok": True},
            },
        )

    monkeypatch.setattr(
        io_input_manifest,
        "collect_input_manifest",
        lambda prepared, metadata: rogue_collector(prepared, metadata),
    )

    io_input_manifest._runner_git_info.cache_clear()
    with (
        patch("swe_runner.run.io.input_manifest.get_git_revision", return_value="abc1234"),
        patch("swe_runner.run.io.input_manifest.get_git_status_porcelain", return_value=""),
    ):
        prepared = _make_prepared(
            tmp_path,
            agent_name="cosh",
            metadata={"docker_image_name": "   "},
        )
        m1 = build_input_manifest(
            agent_name="cosh",
            prepared=prepared,
            manifest_path=tmp_path / "m1.json",
        )
        # Core provenance fields and core files stay protected
        assert m1["schema_version"] == 1
        assert m1["instance_id"] == "django__django-42"
        assert m1["files"]["per_case_prompt"] == {"path": None, "exists": False}
        assert m1["files"]["custom_file"] == {"path": "/ok", "exists": False}
        assert m1["custom_section"] == {"ok": True}
        # Blank docker_image_name falls back to get_docker_image_name(instance)
        assert m1["runtime"]["docker_image_name"].strip() != ""
        assert "django" in m1["runtime"]["docker_image_name"]

        # Mutating returned runner dict must not poison the @lru_cache entry
        m1["runner"]["commit"] = "mutated-by-caller"
        m2 = build_input_manifest(
            agent_name="cosh",
            prepared=prepared,
            manifest_path=tmp_path / "m2.json",
        )
        assert m2["runner"]["commit"] == "abc1234"

    # Build failure must NOT leave behind empty manifest directories
    fail_out = tmp_path / "fail_out"
    with (
        patch(
            "swe_runner.run.io.input_manifest.build_input_manifest",
            side_effect=RuntimeError("boom"),
        ),
        pytest.raises(RuntimeError, match="boom"),
    ):
        write_input_manifest(fail_out, agent_name="cosh", prepared=prepared)
    assert not fail_out.exists()

    # Replace failure must preserve original manifest bytes and clean temp files
    ok_out = tmp_path / "ok_out"
    with patch(
        "swe_runner.run.io.input_manifest._runner_git_info",
        return_value={"repo_root": "/r", "commit": "c1", "dirty": False, "status_porcelain_sha256": "0" * 64},
    ):
        written = write_input_manifest(ok_out, agent_name="cosh", prepared=prepared)
        original_bytes = written.read_bytes()
        assert list(written.parent.glob(".input_manifest.json.*.tmp")) == []

        with (
            patch.object(os, "replace", side_effect=OSError("replace failed")),
            pytest.raises(OSError, match="replace failed"),
        ):
            write_input_manifest(ok_out, agent_name="cosh", prepared=prepared)

        assert written.read_bytes() == original_bytes
        assert list(written.parent.glob(".input_manifest.json.*.tmp")) == []
        assert json.loads(written.read_text(encoding="utf-8"))["instance_id"] == "django__django-42"


def test_collect_input_manifest_merges_readonly_metadata_views_as_plain_dicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_meta: dict[str, object] = {
        "docker_image_name": "img:1",
        "nested": {"value": 1},
    }
    observed: list[tuple[str, object]] = []

    def collector_one(prepared: PreparedAgentRun, metadata: object) -> CollectedInputManifest:
        with pytest.raises(TypeError):
            metadata["mutated"] = "bad"  # type: ignore[index]
        metadata["nested"]["value"] = 2  # type: ignore[index]
        observed.append(("one", metadata["nested"]["value"]))  # type: ignore[index]
        return CollectedInputManifest(sections={"meta": metadata})

    def collector_two(prepared: PreparedAgentRun, metadata: object) -> CollectedInputManifest:
        observed.append(("two", metadata["nested"]["value"]))  # type: ignore[index]
        return CollectedInputManifest()

    monkeypatch.setattr(
        agents_input_manifest,
        "iter_input_manifest_collectors",
        lambda: (collector_one, collector_two),
    )
    monkeypatch.setattr(agents_input_manifest, "_LEGACY_REGISTERED_COLLECTORS", [])

    merged = collect_input_manifest(_make_prepared(tmp_path), raw_meta)

    assert observed == [("one", 2), ("two", 1)]
    assert raw_meta == {"docker_image_name": "img:1", "nested": {"value": 1}}
    assert merged.sections["meta"] == {
        "docker_image_name": "img:1",
        "nested": {"value": 2},
    }
    assert type(merged.sections["meta"]) is dict
    assert type(merged.sections["meta"]["nested"]) is dict
