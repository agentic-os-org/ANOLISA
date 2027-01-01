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

"""Regression tests for Docker image name validation and manifest recording."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from swe_runner.agents.input_manifest import CollectedInputManifest
from swe_runner.agents.lifecycle import PreparedAgentRun
from swe_runner.common.models import AgentConfig, Settings, SWEInstance
from swe_runner.run.io.input_manifest import build_input_manifest
from swe_runner.run.workspace.docker_refs import (
    build_pull_image_name,
    get_docker_image_name,
    image_has_registry,
    normalize_image_name,
)

CONTROL_CHARS = ["\x00", "\x1b", "\x7f", "\u0085", "\u009b"]


def _instance(**overrides: object) -> SWEInstance:
    values: dict[str, object] = {
        "instance_id": "django__django-1234",
        "repo": "django/django",
        "version": "3.2",
        "base_commit": "abc123",
        "problem_statement": "Fix the bug",
        "patch": "gold patch",
        "test_patch": "test patch",
    }
    values.update(overrides)
    return SWEInstance(**values)


def _build_manifest(tmp_path: Path, metadata: dict[str, object]) -> dict[str, Any]:
    prepared = PreparedAgentRun(
        instance=_instance(),
        settings=Settings(
            agent=AgentConfig(name="cosh", timeout=600, step_limit=0, workers=1),
            output={"output_dir": tmp_path / "run"},
        ),
        work_dir=tmp_path / "repo",
        prompt="Solve the issue.",
        timeout=600,
        max_turns=0,
        base_revision="abc123",
        metadata=metadata,
    )
    with (
        patch(
            "swe_runner.run.io.input_manifest.collect_input_manifest",
            return_value=CollectedInputManifest(),
        ),
        patch(
            "swe_runner.run.io.input_manifest._runner_git_info",
            return_value={
                "repo_root": "/repo",
                "commit": "rev",
                "dirty": False,
                "status_porcelain_sha256": "0" * 64,
            },
        ),
    ):
        return build_input_manifest(
            agent_name="cosh",
            prepared=prepared,
            manifest_path=tmp_path / "input_manifest.json",
        )


@pytest.mark.parametrize("control", CONTROL_CHARS)
def test_normalize_image_name_rejects_control_characters(control: str) -> None:
    for image_name in (
        f"org/app{control}:tag",
        f"{control}org/app:tag",
        f"org/app:tag{control}",
    ):
        with pytest.raises(ValueError, match="control characters"):
            normalize_image_name(image_name)
    assert normalize_image_name(" \torg/app:tag\n ") == "org/app:tag"


@pytest.mark.parametrize("field", ["image_name", "docker_image", "instance_id"])
def test_get_docker_image_name_rejects_control_characters(field: str) -> None:
    with pytest.raises(ValueError, match="control characters"):
        get_docker_image_name(_instance(**{field: "org/app\x1b:tag"}))


@pytest.mark.parametrize("control", CONTROL_CHARS)
def test_image_has_registry_rejects_control_characters(control: str) -> None:
    for image_name in (
        f"example.com/org/app{control}:tag",
        f"{control}example.com/org/app:tag",
        f"example.com/org/app:tag{control}",
    ):
        assert image_has_registry(image_name) is False


@pytest.mark.parametrize("control", CONTROL_CHARS)
def test_build_pull_image_name_rejects_control_characters(control: str) -> None:
    with pytest.raises(ValueError, match="control characters"):
        build_pull_image_name(f"org/app{control}:tag", "mirror.local")
    for registry in (f"mirror.local/{control}prefix", f"mirror.local{control}"):
        with pytest.raises(ValueError, match="control characters"):
            build_pull_image_name("org/app:tag", registry)
    with pytest.raises(ValueError, match="control characters"):
        build_pull_image_name("", "mirror.local\x00")


@pytest.mark.parametrize(
    ("image_name", "match"),
    [
        ("org/bad image:tag", "internal whitespace"),
        ("org/bad\ttag:tag", "internal whitespace"),
        ("org/bad\x00image:tag", "control characters"),
        ("org/image:tag\u0085", "control characters"),
        ("\u0085", "control characters"),
    ],
)
def test_build_input_manifest_rejects_invalid_explicit_docker_image_name(
    tmp_path: Path,
    image_name: str,
    match: str,
) -> None:
    with pytest.raises(ValueError, match=match):
        _build_manifest(tmp_path, {"docker_image_name": image_name})


def test_build_input_manifest_normalizes_and_falls_back_for_explicit_image(tmp_path: Path) -> None:
    manifest = _build_manifest(tmp_path, {"docker_image_name": "  registry.example/org/app:tag  "})
    assert manifest["runtime"]["docker_image_name"] == "registry.example/org/app:tag"
    manifest = _build_manifest(tmp_path, {"docker_image_name": " \t\n "})
    assert manifest["runtime"]["docker_image_name"] == "swebench/sweb.eval.x86_64.django_1776_django-1234:latest"
