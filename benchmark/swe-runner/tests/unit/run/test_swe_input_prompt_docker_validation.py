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

"""Regression tests for SWE-runner dataset slicing, prompt UTF-8 loading, and docker refs."""

from __future__ import annotations

from pathlib import Path

import pytest

from swe_runner.common.models import DatasetConfig, SWEInstance
from swe_runner.run.prompting.prompt_resources import (
    SKILL_NAME,
    load_builtin_skill_text,
    load_custom_prompt,
    load_optional_builtin_skill_text,
    load_required_custom_prompt,
)
from swe_runner.run.workspace.docker_refs import (
    build_pull_image_name,
    get_docker_image_name,
    image_has_registry,
    safe_docker_name,
)


def _instance(**overrides: object) -> SWEInstance:
    values = {
        "instance_id": "django__django-1234",
        "repo": "django/django",
        "version": "3.2",
        "base_commit": "abc123",
        "problem_statement": "Fix it",
        "patch": "",
        "test_patch": "",
    }
    values.update(overrides)
    return SWEInstance(**values)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("0:5", (0, 5)),
        ("10:", (10, -1)),
        (":5", (0, 5)),
        (":", (0, -1)),
        (" 2 : 4 ", (2, 4)),
        ("3:3", (3, 3)),
    ],
)
def test_valid_slice_ranges_parse_as_expected(raw: str | None, expected: tuple[int, int] | None) -> None:
    assert DatasetConfig(slice_range=raw).get_slice() == expected


@pytest.mark.parametrize("bad", ["5", "0:5:1", "abc:5", "0:xyz", "-1:5", "0:-1", "5:2", ""])
def test_malformed_or_inverted_slice_ranges_raise_value_error(bad: str) -> None:
    with pytest.raises(ValueError, match="Invalid slice_range"):
        DatasetConfig(slice_range=bad).get_slice()


def test_prompt_and_skill_loaders_handle_invalid_utf8_cleanly(tmp_path: Path) -> None:
    bad = tmp_path / "django__django-11179"
    bad.write_bytes(b"\xff\xfeinvalid-utf8")
    assert load_custom_prompt("django__django-11179", prompts_dir=tmp_path) is None
    with pytest.raises(RuntimeError, match="Failed to load per-case prompt"):
        load_required_custom_prompt("django__django-11179", prompts_dir=tmp_path)

    skill_dir = tmp_path / SKILL_NAME
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_bytes(b"\x80\x81bad-utf8")
    with pytest.raises(RuntimeError, match="Failed to load SWE-bench skill"):
        load_builtin_skill_text(skills_dir=tmp_path)
    assert load_optional_builtin_skill_text(skills_dir=tmp_path) is None


def test_valid_utf8_custom_prompt_and_skill_load_normally(tmp_path: Path) -> None:
    (tmp_path / "case-1").write_text("  检查 UTF-8 提示词  \n", encoding="utf-8")
    skill_dir = tmp_path / SKILL_NAME
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("  skill guidance café  \n", encoding="utf-8")
    assert load_custom_prompt("case-1", prompts_dir=tmp_path) == "检查 UTF-8 提示词"
    assert load_required_custom_prompt("case-1", prompts_dir=tmp_path) == "检查 UTF-8 提示词"
    assert load_optional_builtin_skill_text(skills_dir=tmp_path) == "skill guidance café"


def test_docker_refs_handle_single_segment_images_and_blank_overrides() -> None:
    assert image_has_registry("ubuntu:24.04") is False
    assert image_has_registry("alpine:3.19") is False
    assert image_has_registry("localhost") is False
    assert image_has_registry("localhost/repo:tag") is True
    assert build_pull_image_name("ubuntu:24.04", "mirror.local") == "mirror.local/ubuntu:24.04"
    assert build_pull_image_name("swebench/repo:tag", "   ") == "swebench/repo:tag"
    assert build_pull_image_name("swebench/repo:tag", "///") == "swebench/repo:tag"
    assert safe_docker_name("") == "s-container"
    assert get_docker_image_name(_instance(image_name="   ", docker_image="  ")) == (
        "swebench/sweb.eval.x86_64.django_1776_django-1234:latest"
    )
    assert get_docker_image_name(_instance(image_name="  ", docker_image=" reg/img:1 ")) == "reg/img:1"
