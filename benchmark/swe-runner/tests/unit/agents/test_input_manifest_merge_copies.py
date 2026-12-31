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

"""Deep-copy and merge coverage for collected input manifests."""

from __future__ import annotations

from pathlib import Path
from types import MappingProxyType

import pytest

from swe_runner.agents import PreparedAgentRun
from swe_runner.agents import input_manifest as module
from swe_runner.agents.input_manifest import CollectedInputManifest, collect_input_manifest
from swe_runner.agents.readonly_mapping import ReadOnlyMapping
from swe_runner.common.models import Settings, SWEInstance


def _prepared(tmp_path: Path) -> PreparedAgentRun:
    instance = SWEInstance(
        instance_id="fixture-manifest-merge",
        repo="example/repo",
        version="1",
        base_commit="rev",
        problem_statement="Fix it",
        patch="",
        test_patch="",
    )
    return PreparedAgentRun(
        instance=instance,
        settings=Settings(),
        work_dir=tmp_path,
        prompt="Fix it",
        timeout=60,
        max_turns=0,
    )


def _merge(monkeypatch: pytest.MonkeyPatch, items: list[CollectedInputManifest]) -> CollectedInputManifest:
    monkeypatch.setattr(module, "_LEGACY_REGISTERED_COLLECTORS", [])
    return module._merge_collected_input_manifests(items)


def test_copy_manifest_value_converts_mappings_and_lists() -> None:
    source = {"a": MappingProxyType({"b": [MappingProxyType({"c": 1}), {"d": 2}]})}
    copied = module._copy_manifest_value(source)
    assert copied == {"a": {"b": [{"c": 1}, {"d": 2}]}}
    assert type(copied) is dict
    assert type(copied["a"]) is dict
    assert type(copied["a"]["b"][0]) is dict
    for value in (None, 1, "x", True, 1.5):
        assert module._copy_manifest_value(value) == value


def test_copy_manifest_value_isolates_nested_values() -> None:
    nested = {"list": [{"x": [1, 2]}], "map": {"y": {"z": 3}}}
    copied = module._copy_manifest_value(nested)
    assert copied == nested
    assert copied is not nested
    copied["list"][0]["x"].append(4)
    copied["map"]["y"]["z"] = 9
    assert nested == {"list": [{"x": [1, 2]}], "map": {"y": {"z": 3}}}
    for key in ("list", "map"):
        assert copied[key] is not nested[key]


def test_merge_mapping_entry_replaces_scalar_and_merges_dict() -> None:
    target = {"scalar": 1, "nested": {"a": 1}}
    module._merge_mapping_entry(target, "scalar", {"new": True})
    module._merge_mapping_entry(target, "nested", MappingProxyType({"b": 2}))
    assert target == {"scalar": {"new": True}, "nested": {"a": 1, "b": 2}}
    for key in ("scalar", "nested"):
        assert key in target


def test_merge_collected_manifests_deep_merges_and_copies() -> None:
    first = CollectedInputManifest(
        files={"file": {"path": "/a", "exists": False}},
        sections={"shared": {"alpha": 1, "nested": {"x": 10}}, "only": {"keep": True}},
    )
    second = CollectedInputManifest(
        sections={"shared": {"beta": 2, "nested": {"y": 20}}, "list": [{"item": 1}]},
    )
    merged = module._merge_collected_input_manifests([first, second])
    assert merged.files == {"file": {"path": "/a", "exists": False}}
    assert merged.sections["shared"] == {"alpha": 1, "beta": 2, "nested": {"x": 10, "y": 20}}
    assert merged.sections["only"] == {"keep": True}
    assert merged.sections["list"] == [{"item": 1}]
    merged.sections["shared"]["nested"]["x"] = 99
    merged.sections["list"][0]["item"] = 2
    assert first.sections["shared"]["nested"]["x"] == 10
    assert second.sections["list"][0]["item"] == 1


def test_merge_collected_manifests_rejects_non_manifest_items() -> None:
    for bad in ({}, None, "text", 42):
        with pytest.raises(TypeError, match="Expected CollectedInputManifest item"):
            module._merge_collected_input_manifests([bad])  # type: ignore[list-item]


def test_readonly_mapping_collector_values_become_plain_dicts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def collector(_prepared_run: PreparedAgentRun, metadata: object) -> CollectedInputManifest:
        view = ReadOnlyMapping({"nested": {"value": 1}})
        return CollectedInputManifest(
            files={"file": {"path": "/x", "exists": False}},
            sections={"meta": view, "proxy": MappingProxyType({"deep": MappingProxyType({"n": 2})})},
        )

    monkeypatch.setattr(module, "iter_input_manifest_collectors", lambda: (collector,))
    merged = collect_input_manifest(_prepared(tmp_path), {"docker_image_name": "img:1"})
    assert merged.sections["meta"] == {"nested": {"value": 1}}
    assert merged.sections["proxy"] == {"deep": {"n": 2}}
    assert type(merged.sections["meta"]) is dict
    assert type(merged.sections["proxy"]["deep"]) is dict
    for key in ("meta", "proxy"):
        assert key in merged.sections


def test_validated_mapping_helper_accepts_mapping_and_rejects_other_types() -> None:
    assert module._validated_manifest_mapping(MappingProxyType({"a": 1}), "files") == {"a": 1}
    for bad in (None, [], "text", 3):
        with pytest.raises(TypeError, match="must be a mapping"):
            module._validated_manifest_mapping(bad, "sections")
    for bad_key in ("", " ", "\n"):
        with pytest.raises(ValueError, match="keys must be non-empty strings"):
            module._validated_manifest_mapping({bad_key: 1}, "files")


def test_merge_handles_readonly_mapping_values_and_empty_collectors() -> None:
    item = CollectedInputManifest(
        files={"file": ReadOnlyMapping({"path": "/x", "nested": ReadOnlyMapping({"a": 1})})},
        sections={"section": {"list": [ReadOnlyMapping({"b": 2})]}},
    )
    merged = module._merge_collected_input_manifests([item])
    assert merged.files["file"] == {"path": "/x", "nested": {"a": 1}}
    assert merged.sections["section"] == {"list": [{"b": 2}]}
    for path in ("file",):
        assert type(merged.files[path]) is dict
    assert module._merge_collected_input_manifests([]) == CollectedInputManifest()


def test_copy_manifest_value_preserves_tuple_and_scalar_identity() -> None:
    source = {"tuple": (1, {"a": 2}), "none": None, "flag": False}
    copied = module._copy_manifest_value(source)
    assert copied == {"tuple": (1, {"a": 2}), "none": None, "flag": False}
    assert type(copied) is dict
    for key in ("tuple", "none", "flag"):
        assert key in copied
    assert copied is not source


def test_deep_merge_preserves_earlier_scalar_and_later_nested_values() -> None:
    first = CollectedInputManifest(sections={"s": {"a": 1, "nested": {"x": 1}}})
    second = CollectedInputManifest(sections={"s": {"a": 2, "nested": {"y": 2}}})
    third = CollectedInputManifest(sections={"s": {"nested": {"x": 3}}})
    merged = module._merge_collected_input_manifests([first, second, third])
    assert merged.sections["s"] == {"a": 2, "nested": {"x": 3, "y": 2}}
    for source in (first, second, third):
        if "s" in source.sections:
            assert "nested" in source.sections["s"]


def test_merge_before_next_collector_reuses_a_nested_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = ["compiler.txt"]
    shared = MappingProxyType({"paths": paths})

    def first(_prepared: PreparedAgentRun, _metadata: object) -> CollectedInputManifest:
        return CollectedInputManifest(files={"compiler": shared}, sections={"tools": {"first": shared, "last": 1}})

    def second(_prepared: PreparedAgentRun, _metadata: object) -> CollectedInputManifest:
        paths[:] = ["linker.txt"]
        return CollectedInputManifest(files={"linker": shared}, sections={"tools": {"second": shared, "last": 2}})

    monkeypatch.setattr(module, "iter_input_manifest_collectors", lambda: (first,))
    monkeypatch.setattr(module, "_LEGACY_REGISTERED_COLLECTORS", [second])
    merged = collect_input_manifest(_prepared(tmp_path), {})
    paths.clear()

    compiler = {"paths": ["compiler.txt"]}
    linker = {"paths": ["linker.txt"]}
    assert merged.files == {"compiler": compiler, "linker": linker}
    assert merged.sections == {"tools": {"first": compiler, "second": linker, "last": 2}}


def test_later_collector_cannot_hide_an_invalid_manifest_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fields = {"": "invalid"}

    def first(_prepared: PreparedAgentRun, _metadata: object) -> CollectedInputManifest:
        return CollectedInputManifest(sections=fields)

    def second(_prepared: PreparedAgentRun, _metadata: object) -> CollectedInputManifest:
        fields.clear()
        return CollectedInputManifest()

    monkeypatch.setattr(module, "iter_input_manifest_collectors", lambda: (first, second))
    monkeypatch.setattr(module, "_LEGACY_REGISTERED_COLLECTORS", [])
    with pytest.raises(ValueError, match="sections keys must be non-empty strings"):
        collect_input_manifest(_prepared(tmp_path), {})
    assert fields == {"": "invalid"}
