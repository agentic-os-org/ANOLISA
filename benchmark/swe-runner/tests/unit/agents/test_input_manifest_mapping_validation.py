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

"""Mapping and key validation for agent input manifest collectors."""

from __future__ import annotations

from pathlib import Path
from types import MappingProxyType

import pytest

from swe_runner.agents import PreparedAgentRun
from swe_runner.agents import input_manifest as module
from swe_runner.agents.input_manifest import CollectedInputManifest, collect_input_manifest
from swe_runner.common.models import Settings, SWEInstance


def _prepared(tmp_path: Path) -> PreparedAgentRun:
    instance = SWEInstance(
        instance_id="fixture-manifest",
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


_DEFAULT_METADATA = object()


def _collect(
    monkeypatch: pytest.MonkeyPatch, collector: object, metadata: object = _DEFAULT_METADATA
) -> CollectedInputManifest:
    monkeypatch.setattr(module, "iter_input_manifest_collectors", lambda: (collector,))
    monkeypatch.setattr(module, "_LEGACY_REGISTERED_COLLECTORS", [])
    raw = {"docker_image_name": "img:1"} if metadata is _DEFAULT_METADATA else metadata
    return collect_input_manifest(_prepared(Path("/tmp")), raw)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [None, [], "text", 42, (1, 2)])
@pytest.mark.parametrize("field", ["files", "sections"])
def test_collector_mapping_fields_must_be_mappings(monkeypatch: pytest.MonkeyPatch, field: str, bad: object) -> None:
    def collector(_prepared_run: PreparedAgentRun, _metadata: object) -> CollectedInputManifest:
        if field == "files":
            return CollectedInputManifest(files=bad)  # type: ignore[arg-type]
        return CollectedInputManifest(sections=bad)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match=rf"CollectedInputManifest\.{field} must be a mapping"):
        _collect(monkeypatch, collector)


@pytest.mark.parametrize("bad_key", [1, None, (1, 2), "", " ", "\t", "\n"])
@pytest.mark.parametrize("field", ["files", "sections"])
def test_collector_mapping_keys_must_be_nonempty_strings(
    monkeypatch: pytest.MonkeyPatch, field: str, bad_key: object
) -> None:
    def collector(_prepared_run: PreparedAgentRun, _metadata: object) -> CollectedInputManifest:
        if field == "files":
            return CollectedInputManifest(files={bad_key: {"path": "/x"}})  # type: ignore[dict-item]
        return CollectedInputManifest(sections={bad_key: {"value": 1}})  # type: ignore[dict-item]

    with pytest.raises(ValueError, match=rf"CollectedInputManifest\.{field} keys must be non-empty strings"):
        _collect(monkeypatch, collector)


def test_metadata_must_be_a_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    def collector(_prepared_run: PreparedAgentRun, _metadata: object) -> CollectedInputManifest:
        return CollectedInputManifest()

    for bad in (None, [], "metadata", 42, ("a", "b")):
        with pytest.raises(TypeError, match="metadata must be a mapping"):
            _collect(monkeypatch, collector, bad)


def test_metadata_keys_must_be_strings(monkeypatch: pytest.MonkeyPatch) -> None:
    def collector(_prepared_run: PreparedAgentRun, _metadata: object) -> CollectedInputManifest:
        return CollectedInputManifest()

    for key in (1, None, ("a", "b")):
        with pytest.raises(TypeError, match="metadata keys must be strings"):
            _collect(monkeypatch, collector, {key: "value"})


def test_mapping_proxy_collector_fields_are_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    def collector(_prepared_run: PreparedAgentRun, _metadata: object) -> CollectedInputManifest:
        return CollectedInputManifest(
            files=MappingProxyType({"file_a": {"path": "/a", "exists": False}}),
            sections=MappingProxyType({"section_a": {"nested": MappingProxyType({"value": 1})}}),
        )

    merged = _collect(monkeypatch, collector)
    assert merged.files == {"file_a": {"path": "/a", "exists": False}}
    assert merged.sections == {"section_a": {"nested": {"value": 1}}}
    assert type(merged.files) is dict
    assert type(merged.sections["section_a"]) is dict
    assert type(merged.sections["section_a"]["nested"]) is dict
    for key in ("file_a",):
        assert key in merged.files
    for key in ("section_a",):
        assert key in merged.sections


def test_valid_keys_and_metadata_are_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    def collector(_prepared_run: PreparedAgentRun, metadata: object) -> CollectedInputManifest:
        assert metadata["docker_image_name"] == "img:1"  # type: ignore[index]
        return CollectedInputManifest(
            files={"file-1": {"path": "/x", "exists": True}},
            sections={"section-1": {"ok": True}, "section_2": [1, 2]},
        )

    merged = _collect(monkeypatch, collector)
    for key in ("file-1",):
        assert key in merged.files
    for key in ("section-1", "section_2"):
        assert key in merged.sections
    assert merged.sections["section_2"] == [1, 2]


def test_readonly_mapping_helper_validates_and_copies_metadata() -> None:
    raw = {"docker_image_name": "img:1", "nested": {"value": 1}}
    view = module._readonly_metadata(raw)
    assert view["docker_image_name"] == "img:1"
    view["nested"]["value"] = 2  # type: ignore[index]
    assert raw["nested"]["value"] == 1
    for key in ("docker_image_name", "nested"):
        assert key in view


def test_each_collector_gets_a_fresh_metadata_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int] = []

    def first(_prepared_run: PreparedAgentRun, metadata: object) -> CollectedInputManifest:
        metadata["nested"]["value"] = 10  # type: ignore[index]
        seen.append(metadata["nested"]["value"])  # type: ignore[index]
        return CollectedInputManifest(files={"a": {"path": "/a"}})

    def second(_prepared_run: PreparedAgentRun, metadata: object) -> CollectedInputManifest:
        seen.append(metadata["nested"]["value"])  # type: ignore[index]
        return CollectedInputManifest(sections={"b": {"ok": True}})

    monkeypatch.setattr(module, "iter_input_manifest_collectors", lambda: (first, second))
    monkeypatch.setattr(module, "_LEGACY_REGISTERED_COLLECTORS", [])
    raw = {"nested": {"value": 1}}
    merged = collect_input_manifest(_prepared(Path("/tmp")), raw)
    assert seen == [10, 1]
    for key in ("a",):
        assert key in merged.files
    assert raw["nested"]["value"] == 1
