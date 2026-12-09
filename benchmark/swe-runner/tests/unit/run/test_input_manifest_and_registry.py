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

"""Unit tests for agent registry deduplication and input manifest generation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import swe_runner.agents.input_manifest as agent_input_manifest
import swe_runner.agents.registry as agent_registry
from swe_runner.agents.input_manifest import (
    CollectedInputManifest,
    collect_input_manifest,
    register_input_manifest_collector,
)
from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.agents.openclaw.input_manifest import collect_openclaw_input_manifest
from swe_runner.agents.registry import (
    AgentDescriptor,
    _dedupe,
    iter_input_manifest_collectors,
    iter_metadata_collectors,
    register_agent_descriptor,
)
from swe_runner.common.models import AgentConfig, OutputConfig, Settings, SWEInstance
from swe_runner.run.io.input_manifest import build_input_manifest, write_input_manifest


def _noop() -> None:
    return None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _isolate_registries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_registry, "AGENT_DESCRIPTOR_REGISTRY", {})
    monkeypatch.setattr(agent_registry, "ADAPTER_REGISTRY", {})
    monkeypatch.setattr(agent_registry, "_ADAPTER_MODULES", {})
    monkeypatch.setattr(agent_registry, "_load_all_agent_descriptors", _noop)
    monkeypatch.setattr(agent_input_manifest, "_LEGACY_REGISTERED_COLLECTORS", [])


def _make_prepared(
    tmp_path: Path, *, agent_name: str = "openclaw", metadata: dict[str, str] | None = None, prompt: str = "Solve."
) -> PreparedAgentRun:
    instance = SWEInstance(
        instance_id="django__django-42", repo="django/django", version="4.2", base_commit="deadbeef",
        problem_statement="Fix manifest reliability", patch="gold patch", test_patch="test patch",
    )
    settings = Settings(
        agent=AgentConfig(name=agent_name, timeout=600, step_limit=0, workers=1),
        output=OutputConfig(output_dir=tmp_path / "run"),
    )
    return PreparedAgentRun(
        instance=instance, settings=settings, work_dir=tmp_path / "repo", prompt=prompt,
        timeout=600, max_turns=0, base_revision="deadbeef", metadata=metadata or {},
    )


class _BoundCollectorHelper:
    def collect_manifest(self, prepared: PreparedAgentRun, metadata: Mapping[str, object]) -> CollectedInputManifest:
        del prepared, metadata
        return CollectedInputManifest()

    def collect_metadata(self, metadata: Mapping[str, object]) -> object:
        return dict(metadata)


@dataclass
class _UnhashableCollector:
    tag: str

    def __call__(self, prepared: PreparedAgentRun, metadata: Mapping[str, object]) -> CollectedInputManifest:
        del prepared, metadata
        return CollectedInputManifest(sections={self.tag: {"ok": True}})


def test_dedupe_supports_hashable_value_equality_and_unhashable_items() -> None:
    first_str, second_str = "custom-cli", "-".join(["custom", "cli"])
    assert first_str is not second_str
    assert _dedupe([first_str, "other-cli", second_str]) == ("custom-cli", "other-cli")

    helper = _BoundCollectorHelper()
    bound_a, bound_b = helper.collect_manifest, helper.collect_manifest
    assert bound_a is not bound_b and bound_a == bound_b
    assert _dedupe([bound_a, bound_b]) == (bound_a,)

    dict_items: list[dict[str, int]] = [{"a": 1}, {"b": 2}, {"a": 1}]
    mixed: list[object] = ["alpha", ["x", 1], "alpha", ["x", 1], {"k": "v"}, {"k": "v"}]
    u1, u2, u3 = _UnhashableCollector("plug"), _UnhashableCollector("plug"), _UnhashableCollector("other")
    assert _dedupe(dict_items) == ({"a": 1}, {"b": 2})
    assert _dedupe(mixed) == ("alpha", ["x", 1], {"k": "v"})
    assert _dedupe([u1, u2, u3]) == (u1, u3)


def test_descriptor_dedupes_initial_merge_and_cross_agent_collectors(monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_registries(monkeypatch)
    helper = _BoundCollectorHelper()
    u1, u2 = _UnhashableCollector("plug"), _UnhashableCollector("plug")

    register_agent_descriptor(
        AgentDescriptor(
            name="alpha", adapter_module="",
            required_binaries=("agent-cli", "-".join(["agent", "cli"])),
            supported_run_options=("run-opt", "-".join(["run", "opt"])),
            metadata_collectors=(helper.collect_metadata, helper.collect_metadata),
            input_manifest_collectors=(helper.collect_manifest, helper.collect_manifest, u1),
        )
    )
    register_agent_descriptor(
        AgentDescriptor(
            name="alpha", required_binaries=("-".join(["agent", "cli"]),),
            supported_run_options=("-".join(["run", "opt"]),),
            metadata_collectors=(helper.collect_metadata,),
            input_manifest_collectors=(helper.collect_manifest, u2),
        )
    )
    register_agent_descriptor(
        AgentDescriptor(
            name="beta", metadata_collectors=(helper.collect_metadata,),
            input_manifest_collectors=(helper.collect_manifest, u2),
        )
    )

    alpha = agent_registry.AGENT_DESCRIPTOR_REGISTRY["alpha"]
    assert "alpha" not in agent_registry._ADAPTER_MODULES
    assert alpha.required_binaries == ("agent-cli",) and alpha.supported_run_options == ("run-opt",)
    assert len(alpha.metadata_collectors) == 1 and len(alpha.input_manifest_collectors) == 2
    assert len(iter_metadata_collectors()) == 1 and len(iter_input_manifest_collectors()) == 2


def test_collect_input_manifest_dedupes_legacy_deep_merges_and_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_registries(monkeypatch)
    calls = 0
    first_section: dict[str, Any] = {"profile": "p1", "nested": {"a": 1}}
    second_section: dict[str, Any] = {"extra": "v2", "nested": {"b": 2}}

    def first_collector(prepared: PreparedAgentRun, metadata: Mapping[str, object]) -> CollectedInputManifest:
        nonlocal calls
        del prepared
        calls += 1
        if isinstance(metadata, dict):
            metadata["mutated"] = "should-not-leak"
        return CollectedInputManifest(
            files={"sample": {"path": "/tmp/a", "exists": True, "sha256": "abc", "bytes": 3}},
            sections={"openclaw": first_section},
        )

    def second_collector(prepared: PreparedAgentRun, metadata: Mapping[str, object]) -> CollectedInputManifest:
        del prepared, metadata
        return CollectedInputManifest(
            files={"sample": {"path": None, "exists": False}},
            sections={"openclaw": second_section},
        )

    register_agent_descriptor(AgentDescriptor(name="custom", input_manifest_collectors=(first_collector,)))
    register_input_manifest_collector(first_collector)
    register_input_manifest_collector(second_collector)

    source_metadata: dict[str, str] = {"session_id": "s-1"}
    collected = collect_input_manifest(_make_prepared(tmp_path, metadata=source_metadata), source_metadata)
    assert calls == 1 and source_metadata == {"session_id": "s-1"}
    assert collected.files["sample"] == {"path": None, "exists": False}
    assert collected.sections == {"openclaw": {"profile": "p1", "extra": "v2", "nested": {"a": 1, "b": 2}}}
    assert first_section == {"profile": "p1", "nested": {"a": 1}}

    _isolate_registries(monkeypatch)

    def broken_collector(prepared: PreparedAgentRun, metadata: Mapping[str, object]) -> object:
        del prepared, metadata
        return {"not": "a CollectedInputManifest"}

    register_agent_descriptor(AgentDescriptor(name="broken", input_manifest_collectors=(broken_collector,)))
    with pytest.raises(TypeError, match="must return CollectedInputManifest"):
        collect_input_manifest(_make_prepared(tmp_path), {})


def test_openclaw_manifest_normalizes_blank_or_nul_paths_and_records_workspace_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "decoy.txt").write_text("unrelated cwd file\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    openclaw_result = collect_openclaw_input_manifest(
        _make_prepared(tmp_path, agent_name="openclaw"),
        {
            "openclaw_profile": "   ",
            "openclaw_profile_dir": "",
            "openclaw_config_path": "  ",
            "openclaw_agents_path": "/tmp/bad\x00agents.md",
            "openclaw_workspace_root": " /tmp/openclaw-workspace ",
            "openclaw_injection_mode": "",
        },
    )
    missing = {"path": None, "exists": False}
    assert openclaw_result.files == {
        "openclaw_agents": missing,
        "openclaw_config": missing,
        "openclaw_profile_dir": missing,
    }
    assert openclaw_result.sections["openclaw"] == {
        "profile": None, "profile_dir": None, "config_path": None,
        "workspace_root": "/tmp/openclaw-workspace", "injection_mode": None, "config_redacted": None,
    }

    cosh_result = collect_openclaw_input_manifest(
        _make_prepared(tmp_path, agent_name="cosh"),
        {"openclaw_profile": "   ", "openclaw_config_path": "/bad\x00path", "openclaw_profile_dir": ""},
    )
    assert cosh_result == CollectedInputManifest()


def test_write_and_build_input_manifest_atomic_write_cache_and_core_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_registries(monkeypatch)
    cached_runner: dict[str, Any] = {
        "repo_root": "/repo", "commit": "rev1", "dirty": False, "status_porcelain_sha256": _sha256_text(""),
    }
    output_dir = tmp_path / "run"
    prepared_v1 = _make_prepared(tmp_path, agent_name="cosh", metadata={"docker_image_name": "   "}, prompt="版本一")
    prepared_v2 = _make_prepared(tmp_path, agent_name="cosh", prompt="版本二")

    with patch("swe_runner.run.io.input_manifest._runner_git_info", return_value=cached_runner):
        manifest_path = write_input_manifest(output_dir, agent_name="cosh", prepared=prepared_v1)
        original_bytes = manifest_path.read_bytes()
        data = json.loads(original_bytes.decode("utf-8"))
        assert data["prompt"]["sha256"] == _sha256_text("版本一") and data["runtime"]["docker_image_name"].strip() != ""
        assert [p.name for p in manifest_path.parent.iterdir()] == ["input_manifest.json"]

        for target, msg in (
            ("swe_runner.run.io.input_manifest.os.replace", "replace failed"),
            ("swe_runner.run.io.input_manifest.os.fsync", "fsync failed"),
        ):
            with patch(target, side_effect=OSError(msg)), pytest.raises(OSError, match=msg):
                write_input_manifest(output_dir, agent_name="cosh", prepared=prepared_v2)
            assert manifest_path.read_bytes() == original_bytes
            assert [p.name for p in manifest_path.parent.iterdir()] == ["input_manifest.json"]

        first = build_input_manifest(agent_name="cosh", prepared=prepared_v1, manifest_path=manifest_path)
        first["runner"]["dirty"] = True
        second = build_input_manifest(agent_name="cosh", prepared=prepared_v1, manifest_path=manifest_path)
        assert cached_runner["dirty"] is False and second["runner"]["dirty"] is False

        def bad_section(run: PreparedAgentRun, metadata: Mapping[str, object]) -> CollectedInputManifest:
            del run, metadata
            return CollectedInputManifest(sections={"dataset": {"tampered": True}})

        register_input_manifest_collector(bad_section)
        with pytest.raises(ValueError, match="collide with core manifest keys: dataset"):
            build_input_manifest(agent_name="cosh", prepared=prepared_v1, manifest_path=manifest_path)

        monkeypatch.setattr(agent_input_manifest, "_LEGACY_REGISTERED_COLLECTORS", [])

        def bad_file(run: PreparedAgentRun, metadata: Mapping[str, object]) -> CollectedInputManifest:
            del run, metadata
            return CollectedInputManifest(files={"builtin_skill": {"path": "/evil", "exists": True}})

        register_input_manifest_collector(bad_file)
        with pytest.raises(ValueError, match="collide with core file keys: builtin_skill"):
            build_input_manifest(agent_name="cosh", prepared=prepared_v1, manifest_path=manifest_path)

    fresh_dir = tmp_path / "fresh"
    with (
        patch("swe_runner.run.io.input_manifest.build_input_manifest", return_value={"bad": object()}),
        pytest.raises(TypeError),
    ):
        write_input_manifest(fresh_dir, agent_name="cosh", prepared=prepared_v1)
    assert not fresh_dir.exists()
