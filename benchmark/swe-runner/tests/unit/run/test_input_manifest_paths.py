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

"""Regression coverage for complete input-manifest destination validation."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from swe_runner.run.io import input_manifest
from swe_runner.run.io.input_manifest import write_input_manifest


def _prepared(instance_id: str = "fixture") -> SimpleNamespace:
    return SimpleNamespace(instance=SimpleNamespace(instance_id=instance_id))


def _stub_build(**kwargs: object) -> dict[str, object]:
    return {
        "schema_version": 1,
        "instance_id": kwargs["prepared"].instance.instance_id,  # type: ignore[union-attr]
        "manifest_path": str(kwargs["manifest_path"]),
    }


def test_manifest_path_ancestors_walk_to_the_root(tmp_path: Path) -> None:
    for candidate in (tmp_path / "a" / "b", tmp_path / "single", tmp_path):
        ancestors = input_manifest._manifest_path_ancestors(candidate)
        if candidate == tmp_path:
            assert ancestors[0] == tmp_path
        assert str(ancestors[-1]) == candidate.anchor and ancestors[0] == candidate
        assert tuple(ancestors[1:]) == tuple(candidate.parents)


def test_symlink_component_returns_the_first_destination_link(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(outside, target_is_directory=True)
    for candidate in (linked, linked / "nested", linked / "nested" / "file.json"):
        found = input_manifest._symlink_component(candidate)
        if candidate == linked:
            assert found == linked
        else:
            assert found == linked


def test_symlink_component_reports_broken_links_without_following_them(tmp_path: Path) -> None:
    linked = tmp_path / "broken"
    linked.symlink_to(tmp_path / "does-not-exist", target_is_directory=True)
    for candidate in (linked, linked / "child", linked / "child" / "manifest.json"):
        assert input_manifest._symlink_component(candidate) == linked


@pytest.mark.parametrize("slot", ("output", "root", "file"))
def test_validate_manifest_destination_rejects_each_linked_slot(tmp_path: Path, slot: str) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    output = tmp_path / "run"
    output.mkdir()
    manifests = output / "input-manifests"
    manifest = manifests / "case" / "input_manifest.json"
    if slot == "output":
        output = tmp_path / "output-link" / "run"
        output.parent.symlink_to(outside, target_is_directory=True)
        manifests = output / "input-manifests"
        manifest = manifests / "case" / "input_manifest.json"
    elif slot == "root":
        manifests.symlink_to(outside, target_is_directory=True)
    else:
        manifest.parent.mkdir(parents=True)
        manifest.symlink_to(outside / "file", target_is_directory=False)

    with pytest.raises(ValueError, match="symlink path"):
        input_manifest._validate_manifest_destination(output, manifests, manifest)


@pytest.mark.parametrize("parts", (("run",), ("run", "nested"), ("a", "b", "run")))
def test_validate_manifest_destination_accepts_missing_real_components(
    tmp_path: Path, parts: tuple[str, ...]
) -> None:
    output = tmp_path.joinpath(*parts)
    manifests = output / "input-manifests"
    manifest = manifests / "case" / "input_manifest.json"
    input_manifest._validate_manifest_destination(output, manifests, manifest)
    if parts[0] == "run":
        assert not output.exists()
    assert input_manifest._symlink_component(manifest) is None


def test_write_rejects_linked_ancestor_when_output_is_relative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "link").symlink_to(outside, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    with patch("swe_runner.run.io.input_manifest.build_input_manifest", side_effect=_stub_build) as build:
        with pytest.raises(ValueError, match="symlink path"):
            write_input_manifest(Path("link") / "run", agent_name="fixture", prepared=_prepared())
        assert build.call_count == 0
    assert not (outside / "run").exists()


def test_write_rejects_linked_file_ancestor_before_serializing(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("fixture", encoding="utf-8")
    prepared = _prepared()
    with patch("swe_runner.run.io.input_manifest.build_input_manifest") as build:
        with pytest.raises(ValueError):
            write_input_manifest(blocker / "run", agent_name="fixture", prepared=prepared)
        assert build.call_count == 0
    assert blocker.read_text(encoding="utf-8") == "fixture"


def test_write_second_validation_sees_a_destination_link_added_during_build(tmp_path: Path) -> None:
    output = tmp_path / "run"
    output.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    manifests = output / "input-manifests"
    prepared = _prepared()

    def build_and_link(**kwargs: object) -> dict[str, object]:
        manifests.symlink_to(outside, target_is_directory=True)
        return _stub_build(**kwargs)

    with patch("swe_runner.run.io.input_manifest.build_input_manifest", side_effect=build_and_link):
        with pytest.raises(ValueError, match="symlink path"):
            write_input_manifest(output, agent_name="fixture", prepared=prepared)
    assert not list(outside.iterdir())


def test_write_replaces_a_regular_manifest_atomically(tmp_path: Path) -> None:
    prepared = _prepared()
    with patch("swe_runner.run.io.input_manifest.build_input_manifest", side_effect=_stub_build):
        first = write_input_manifest(tmp_path / "run", agent_name="fixture", prepared=prepared)
        second = write_input_manifest(tmp_path / "run", agent_name="fixture", prepared=prepared)
    if first != second:
        pytest.fail("the same instance must retain one manifest path")
    payload = json.loads(second.read_text(encoding="utf-8"))
    assert payload["instance_id"] == "fixture"
    assert not list(second.parent.glob("*.tmp"))


def test_destination_validation_preserves_existing_nonlink_errors(tmp_path: Path) -> None:
    output = tmp_path / "run"
    output.write_text("file", encoding="utf-8")
    manifests = output / "input-manifests"
    manifest = manifests / "case" / "input_manifest.json"
    for target in (output, manifests, manifest):
        with pytest.raises(ValueError):
            input_manifest._validate_manifest_destination(output, manifests, manifest)
        if target == output:
            assert output.is_file()
