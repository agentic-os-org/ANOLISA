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

"""Tests for per-instance input manifests."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from swe_runner.agents.input_manifest import CollectedInputManifest
from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.common.models import AgentConfig, Settings, SWEInstance
from swe_runner.run.io import input_manifest
from swe_runner.run.io.input_manifest import build_input_manifest, selected_manifest_paths, write_input_manifest


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_instance() -> SWEInstance:
    return SWEInstance(
        instance_id="django__django-1",
        repo="django/django",
        version="3.2",
        base_commit="abc123",
        problem_statement="Fix the bug",
        patch="gold patch",
        test_patch="test patch",
    )


def test_write_input_manifest_records_hashes_and_redacts_openclaw_config(tmp_path: Path) -> None:
    agents_path = tmp_path / "openclaw-workspace" / "AGENTS.md"
    agents_path.parent.mkdir(parents=True)
    agents_path.write_text("# Repository Task Guidelines\n", encoding="utf-8")

    profile_dir = tmp_path / "run" / "openclaw-profiles" / "django__django-1"
    profile_dir.mkdir(parents=True)
    config_path = profile_dir / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "providers": {
                    "bailian-token-plan": {"apiKey": "secret-value", "baseURL": "https://example.test"},
                    "openai": {"apiKey": "secret-value", "baseURL": "https://openai.example.test"},
                },
                "agents": {"defaults": {"skipBootstrap": True}, "params": {"temperature": 0, "top_p": 1}},
            }
        ),
        encoding="utf-8",
    )

    prepared = PreparedAgentRun(
        instance=_make_instance(),
        settings=Settings(
            agent=AgentConfig(name="openclaw", timeout=1200, step_limit=0, workers=2),
            output={"output_dir": tmp_path / "run"},
        ),
        work_dir=tmp_path / "repo",
        prompt="Solve the following issue.",
        timeout=1200,
        max_turns=0,
        base_revision="abc123",
        metadata={
            "docker_image_name": "swebench/sweb.eval.x86_64.django_1776_django-1:latest",
            "openclaw_agents_path": str(agents_path),
            "openclaw_config_path": str(config_path),
            "openclaw_profile": "swebench-django__django-1-deadbeef",
            "openclaw_profile_dir": str(profile_dir),
            "openclaw_injection_mode": "common",
        },
    )

    with patch(
        "swe_runner.run.io.input_manifest._runner_git_info",
        return_value={
            "repo_root": "/repo",
            "commit": "rev",
            "dirty": False,
            "status_porcelain_sha256": _sha256_text(""),
        },
    ):
        manifest_path = write_input_manifest(tmp_path / "run", agent_name="openclaw", prepared=prepared)

    assert manifest_path == (
        tmp_path
        / "run"
        / "input-manifests"
        / f"instance-django__django-1--{_sha256_text('django__django-1')}"
        / "input_manifest.json"
    )
    data = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert data["schema_version"] == 1
    assert data["instance_id"] == "django__django-1"
    assert data["agent_name"] == "openclaw"
    assert data["dataset"]["repo"] == "django/django"
    assert data["dataset"]["problem_statement"]["sha256"] == _sha256_text("Fix the bug")
    assert data["dataset"]["reference_patch"]["sha256"] == _sha256_text("gold patch")
    assert data["prompt"]["sha256"] == _sha256_text("Solve the following issue.")
    assert data["runtime"]["docker_image_name"] == "swebench/sweb.eval.x86_64.django_1776_django-1:latest"
    assert data["files"]["openclaw_agents"]["sha256"] == _sha256_text("# Repository Task Guidelines\n")
    assert data["files"]["openclaw_config"]["exists"] is True
    assert data["files"]["openclaw_profile_dir"]["file_count"] == 1
    assert data["openclaw"]["config_redacted"]["providers"]["bailian-token-plan"]["apiKey"] == "<redacted>"
    assert data["openclaw"]["config_redacted"]["providers"]["bailian-token-plan"]["baseURL"] == "https://example.test"
    assert data["openclaw"]["config_redacted"]["providers"]["openai"]["apiKey"] == "<redacted>"
    assert data["openclaw"]["config_redacted"]["providers"]["openai"]["baseURL"] == "https://openai.example.test"
    assert data["openclaw"]["config_redacted"]["agents"]["params"]["temperature"] == 0


def test_write_input_manifest_records_configured_builtin_skill_when_enabled(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    skill_path = skills_dir / "swe-bench-patch-generation" / "SKILL.md"
    skill_path.parent.mkdir(parents=True)
    skill_path.write_text("# SWE-bench Patch Generation\n", encoding="utf-8")

    prepared = PreparedAgentRun(
        instance=_make_instance(),
        settings=Settings(
            agent=AgentConfig(
                name="openclaw",
                timeout=1200,
                step_limit=0,
                workers=2,
                use_skill=True,
                skills_dir=skills_dir,
            ),
            output={"output_dir": tmp_path / "run"},
        ),
        work_dir=tmp_path / "repo",
        prompt="Solve the following issue.",
        timeout=1200,
        max_turns=0,
        base_revision="abc123",
        metadata={
            "docker_image_name": "swebench/sweb.eval.x86_64.django_1776_django-1:latest",
            "openclaw_injection_mode": "skill",
        },
    )

    with patch(
        "swe_runner.run.io.input_manifest._runner_git_info",
        return_value={
            "repo_root": "/repo",
            "commit": "rev",
            "dirty": False,
            "status_porcelain_sha256": _sha256_text(""),
        },
    ):
        manifest_path = write_input_manifest(tmp_path / "run", agent_name="openclaw", prepared=prepared)

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    builtin_skill = data["files"]["builtin_skill"]

    assert builtin_skill["exists"] is True
    assert builtin_skill["path"] == str(skill_path)
    assert builtin_skill["bytes"] > 0
    assert len(builtin_skill["sha256"]) == 64


def test_write_input_manifest_omits_openclaw_section_for_other_agents(tmp_path: Path) -> None:
    prepared = PreparedAgentRun(
        instance=_make_instance(),
        settings=Settings(
            agent=AgentConfig(name="cosh", timeout=1200, step_limit=0, workers=2),
            output={"output_dir": tmp_path / "run"},
        ),
        work_dir=tmp_path / "repo",
        prompt="Solve the following issue.",
        timeout=1200,
        max_turns=0,
        base_revision="abc123",
        metadata={
            "docker_image_name": "swebench/sweb.eval.x86_64.django_1776_django-1:latest",
        },
    )

    with patch(
        "swe_runner.run.io.input_manifest._runner_git_info",
        return_value={
            "repo_root": "/repo",
            "commit": "rev",
            "dirty": False,
            "status_porcelain_sha256": _sha256_text(""),
        },
    ):
        manifest_path = write_input_manifest(tmp_path / "run", agent_name="cosh", prepared=prepared)

    data = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert "openclaw" not in data
    assert "openclaw_agents" not in data["files"]
    assert "openclaw_config" not in data["files"]
    assert "openclaw_profile_dir" not in data["files"]


def _path_prepared(tmp_path: Path, instance_id: str = "path-case") -> PreparedAgentRun:
    return PreparedAgentRun(
        instance=SWEInstance(
            instance_id=instance_id,
            repo="org/project",
            version="1",
            base_commit="revision",
            problem_statement="path safety",
            patch="",
            test_patch="",
        ),
        settings=Settings(
            agent=AgentConfig(name="fixture", timeout=30, step_limit=1, workers=1),
            output={"output_dir": tmp_path / "run"},
        ),
        work_dir=tmp_path / "repo",
        prompt="path safety",
        timeout=30,
        max_turns=1,
        base_revision="revision",
        metadata={},
    )


def _stub_manifest_build() -> dict[str, str]:
    return {"schema_version": "1", "instance_id": "path-case"}


@pytest.mark.parametrize("slot", ("output", "manifests", "case"))
def test_write_rejects_symlinked_destination_ancestors_before_build(
    tmp_path: Path, slot: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    run_root = tmp_path / "run"
    run_root.mkdir()
    prepared = _path_prepared(tmp_path)
    if slot == "output":
        destination = tmp_path / "linked" / "nested"
        destination.parent.symlink_to(outside, target_is_directory=True)
    elif slot == "manifests":
        destination = run_root
        (run_root / "input-manifests").symlink_to(outside, target_is_directory=True)
    else:
        destination = run_root
        case_dir = input_manifest._manifest_path(run_root, prepared.instance.instance_id).parent
        case_dir.parent.mkdir(parents=True)
        case_dir.symlink_to(outside, target_is_directory=True)

    with patch("swe_runner.run.io.input_manifest.build_input_manifest", side_effect=_stub_manifest_build) as build:
        with pytest.raises(ValueError, match="symlink path"):
            write_input_manifest(destination, agent_name="fixture", prepared=prepared)
        assert build.call_count == 0
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("relative_parts", (("run",), ("nested", "run"), ("a", "b", "run")))
def test_write_allows_nested_real_destinations(tmp_path: Path, relative_parts: tuple[str, ...]) -> None:
    destination = tmp_path.joinpath(*relative_parts)
    prepared = _path_prepared(tmp_path)
    with patch(
        "swe_runner.run.io.input_manifest.build_input_manifest",
        return_value=_stub_manifest_build(),
    ):
        written = write_input_manifest(destination, agent_name="fixture", prepared=prepared)
    if len(relative_parts) > 1:
        assert written.parent.parent.parent.is_relative_to(tmp_path)
    assert written.is_file()
    assert json.loads(written.read_text(encoding="utf-8")) == _stub_manifest_build()


def test_write_rejects_broken_symlink_ancestor_without_creating_siblings(tmp_path: Path) -> None:
    missing_target = tmp_path / "missing-target"
    linked = tmp_path / "broken"
    linked.symlink_to(missing_target, target_is_directory=True)
    prepared = _path_prepared(tmp_path)
    for candidate in (linked / "run", linked / "other" / "run"):
        with patch("swe_runner.run.io.input_manifest.build_input_manifest") as build:
            with pytest.raises(ValueError):
                write_input_manifest(candidate, agent_name="fixture", prepared=prepared)
            assert build.call_count == 0
    assert not missing_target.exists()


def test_write_revalidates_destination_after_creating_missing_directories(tmp_path: Path) -> None:
    prepared = _path_prepared(tmp_path)
    real_validate = input_manifest._validate_manifest_destination
    with patch(
        "swe_runner.run.io.input_manifest.build_input_manifest",
        return_value=_stub_manifest_build(),
    ), patch(
        "swe_runner.run.io.input_manifest._validate_manifest_destination",
        wraps=real_validate,
    ) as validate:
        write_input_manifest(tmp_path / "fresh" / "run", agent_name="fixture", prepared=prepared)
    assert validate.call_count == 3
    assert all(call.args[0].is_relative_to(tmp_path) for call in validate.call_args_list)


def test_selected_manifest_paths_keeps_distinct_instance_id_paths(tmp_path: Path) -> None:
    ids = ("project__one", "project__two", "project/three")
    selected = selected_manifest_paths(tmp_path, ids)
    for path, instance_id in selected.items():
        if instance_id == "project/three":
            assert path.name == "input_manifest.json"
        assert path.parent.name.endswith(_sha256_text(instance_id))
    assert tuple(selected.values()) == ids


def test_build_input_manifest_sorts_extension_keys_for_stable_json(tmp_path: Path) -> None:
    prepared = _path_prepared(tmp_path)
    collected = CollectedInputManifest(
        files={"z_file": {"path": "z"}, "a_file": {"path": "a"}},
        sections={"z_section": {"value": 1}, "a_section": {"value": 2}},
    )
    with patch("swe_runner.run.io.input_manifest.collect_input_manifest", return_value=collected), patch(
        "swe_runner.run.io.input_manifest._runner_git_info",
        return_value={"repo_root": "/repo", "commit": "rev", "dirty": False, "status_porcelain_sha256": ""},
    ):
        payload = build_input_manifest(
            agent_name="fixture",
            prepared=prepared,
            manifest_path=tmp_path / "input_manifest.json",
        )
    assert list(payload["files"]) == ["per_case_prompt", "builtin_skill", "a_file", "z_file"]
    assert list(payload)[:8] == [
        "schema_version", "manifest_path", "instance_id", "agent_name",
        "dataset", "settings", "runtime", "prompt",
    ]
    assert list(payload)[-2:] == ["a_section", "z_section"]


def test_write_records_the_exact_destination_path_in_payload(tmp_path: Path) -> None:
    prepared = _path_prepared(tmp_path)
    captured: dict[str, Path] = {}

    def build(**kwargs: object) -> dict[str, str]:
        captured["path"] = kwargs["manifest_path"]  # type: ignore[assignment]
        return _stub_manifest_build()

    destination = tmp_path / "nested" / "run"
    with patch("swe_runner.run.io.input_manifest.build_input_manifest", side_effect=build):
        written = write_input_manifest(destination, agent_name="fixture", prepared=prepared)
    if os.name == "nt":
        assert captured["path"].drive == written.drive
    assert captured["path"] == written
    assert written.is_relative_to(destination)
