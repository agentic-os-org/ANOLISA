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

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from swe_runner.common.models import SWEInstance
from swe_runner.run.workspace.docker_refs import (
    build_pull_image_name,
    default_work_dir,
    default_workspace_root,
    get_docker_image_name,
    image_has_registry,
    safe_docker_name,
)


def _instance(**overrides: Any) -> SWEInstance:
    values: dict[str, Any] = {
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


def test_safe_docker_name_sanitizes_and_prefixes_leading_non_alnum() -> None:
    assert safe_docker_name("django__django-1234") == "django__django-1234"
    assert safe_docker_name("foo bar/baz") == "foo-bar-baz"
    assert safe_docker_name("repo@sha256:abc") == "repo-sha256-abc"
    assert safe_docker_name("__leading") == "s__leading"


def test_default_workspace_paths_are_instance_scoped() -> None:
    assert default_work_dir("django__django-1234") == Path("/tmp/swebench_work_django__django-1234")
    assert default_work_dir("repo/name with space") == Path("/tmp/swebench_work_repo_name_with_space")
    assert default_workspace_root("repo/name with space") == default_work_dir("repo/name with space")


def test_get_docker_image_name_prefers_explicit_fields() -> None:
    assert get_docker_image_name(_instance()) == "swebench/sweb.eval.x86_64.django_1776_django-1234:latest"
    assert get_docker_image_name(_instance(docker_image="registry/docker:1")) == "registry/docker:1"
    instance_with_both_images = _instance(
        image_name="registry/image:2",
        docker_image="registry/docker:1",
    )
    assert get_docker_image_name(instance_with_both_images) == "registry/image:2"


@pytest.mark.parametrize("field", ["image_name", "docker_image", "instance_id"])
def test_get_docker_image_name_rejects_internal_whitespace(field: str) -> None:
    instance = _instance(**{field: "bad name"})
    with pytest.raises(ValueError, match="whitespace"):
        get_docker_image_name(instance)


def test_image_has_registry_rejects_internal_whitespace() -> None:
    assert not image_has_registry("example.com/org/app:bad tag")


@pytest.mark.parametrize(
    ("image", "registry"),
    [
        ("example.com/org/app:bad tag", None),
        ("example.com/org/app:bad tag", "mirror.local"),
        ("org/app:tag", "mirror.local/bad prefix"),
    ],
)
def test_build_pull_image_name_rejects_internal_whitespace(image: str, registry: str | None) -> None:
    with pytest.raises(ValueError, match="whitespace"):
        build_pull_image_name(image, registry)


def test_build_pull_image_name_applies_registry_without_duplicating_existing_registry() -> None:
    assert image_has_registry("localhost/repo:tag") is True
    assert image_has_registry("example.com/repo:tag") is True
    assert image_has_registry("swebench/repo:tag") is False
    assert build_pull_image_name("swebench/repo:tag", None) == "swebench/repo:tag"
    assert build_pull_image_name("swebench/repo:tag", "mirror.local") == "mirror.local/swebench/repo:tag"
    assert build_pull_image_name(" org/app:tag ", " mirror.local/ ") == "mirror.local/org/app:tag"
    assert build_pull_image_name("example.com/swebench/repo:tag", "mirror.local/") == "mirror.local/swebench/repo:tag"


@pytest.mark.parametrize(
    "image_name",
    [
        "localhost:²/org/app:latest",
        "[::1]:²/org/app:latest",
        "registry.local:³⁰/org/app:latest",
        "localhost:８０/org/app:latest",
        "[::1]:５０００/org/app:latest",
        "localhost:٥٠٠٠/org/app:latest",
        "localhost:0/org/app:latest",
        "localhost:080/org/app:latest",
        "localhost:00000/org/app:latest",
        "localhost:65536/org/app:latest",
        "localhost:" + "9" * 5000 + "/org/app:latest",
        "[::1]:0/org/app:latest",
        "[::1]:0080/org/app:latest",
        "[::1]:65536/org/app:latest",
        "[::1]:" + "0" * 5000 + "80/org/app:latest",
        "[::1]:" + "9" * 5000 + "/org/app:latest",
    ],
)
def test_image_has_registry_rejects_invalid_and_non_ascii_ports(image_name: str) -> None:
    assert image_has_registry(image_name) is False


@pytest.mark.parametrize(
    "image_name",
    [
        "localhost:1/org/app:latest",
        "localhost:65535/org/app:latest",
        "[::1]/org/app:latest",
        "[::1]:1/org/app:latest",
        "[::1]:5000/org/app:latest",
        "[::1]:65535/org/app:latest",
        "[2001:db8::1]/org/app:latest",
        "[2001:db8::1]:443/org/app:latest",
        "[::ffff:192.0.2.128]:5000/org/app:latest",
    ],
)
def test_image_has_registry_accepts_valid_ports_and_bracketed_ipv6_hosts(image_name: str) -> None:
    assert image_has_registry(image_name) is True


@pytest.mark.parametrize(
    "image_name",
    [
        "[:::]/org/app:latest",
        "[::1::2]/org/app:latest",
        "[1:2:3:4:5:6:7:8:9]/org/app:latest",
        "[::999.999.999.999]/org/app:latest",
        "[fe80::1%eth0]/org/app:latest",
        "[]/org/app:latest",
        "[127.0.0.1]/org/app:latest",
        "[::1]extra/org/app:latest",
        "[::1/org/app:latest",
        "example.com\n/org/app:latest",
        "myreg\n:5000/org/app:latest",
        "[::1]\n/org/app:latest",
        "[::1\n]/org/app:latest",
        "localhost:5000\n/org/app:latest",
    ],
)
def test_image_has_registry_rejects_malformed_ipv6_and_newline_hosts(image_name: str) -> None:
    assert image_has_registry(image_name) is False


def test_build_pull_image_name_handles_ipv6_non_ascii_ports_blank_and_prefixed_mirrors() -> None:
    assert image_has_registry("localhost:5000/org/app:latest") is True
    assert image_has_registry("myregistry:5000/org/app:latest") is True
    assert image_has_registry(":5000/org/app:latest") is False
    assert image_has_registry("a:b:c/org/app:latest") is False
    assert image_has_registry("../org/app:latest") is False
    assert image_has_registry("localhost///") is False
    assert build_pull_image_name("", "mirror.local") == ""
    assert build_pull_image_name("   ", "mirror.local") == ""
    assert build_pull_image_name("swebench/repo:tag", "   ") == "swebench/repo:tag"
    assert build_pull_image_name("mirror.local/swebench/repo:tag", "mirror.local/") == "mirror.local/swebench/repo:tag"
    assert build_pull_image_name("swebench/repo:tag", "mirror.local/swebench") == "mirror.local/swebench/repo:tag"
    assert (
        build_pull_image_name("mirror.local/swebench/repo:tag", "[::1]:5000/swebench") == "[::1]:5000/swebench/repo:tag"
    )
    assert build_pull_image_name("other/repo:tag", "mirror.local/swebench") == "mirror.local/swebench/other/repo:tag"
    assert build_pull_image_name("[::1]:5000/swebench/repo:tag", "mirror.local") == "mirror.local/swebench/repo:tag"
    assert build_pull_image_name("[:::]/swebench/repo:tag", "mirror.local") == "mirror.local/[:::]/swebench/repo:tag"
    assert (
        build_pull_image_name("localhost:²/swebench/repo:tag", "mirror.local")
        == "mirror.local/localhost:²/swebench/repo:tag"
    )


def test_image_has_registry_uppercase_edge_cases() -> None:
    for image_name in (
        "Example:0/repo:tag",
        "Example:65536/repo:tag",
        "Example:abc/repo:tag",
        "Example:1:2/repo:tag",
        "[::1/repo:tag",
        "[fe80::1%25eth0]/repo:tag",
    ):
        assert image_has_registry(image_name) is False
        assert build_pull_image_name(image_name, "mirror.local") == f"mirror.local/{image_name}"

    assert image_has_registry("LOCALHOST:5000/repo:tag") is True
    assert build_pull_image_name("LOCALHOST:5000/repo:tag", "mirror.local") == "mirror.local/repo:tag"


def test_image_has_registry_uppercase_normalizes_whitespace_and_passes_repository_through() -> None:
    assert image_has_registry("Example/repo:tag\n") is True
    assert build_pull_image_name("Example/repo:tag\n", "mirror.local") == "mirror.local/repo:tag"
    assert build_pull_image_name("Example/Repo", "mirror.local") == "mirror.local/Repo"
    assert build_pull_image_name("Example//repo", "mirror.local") == "mirror.local//repo"
    assert build_pull_image_name("Example/ns/", "mirror.local/ns") == "mirror.local/ns/"


@pytest.mark.parametrize(
    "image_name",
    [
        "999.999.999.999/org/repo:tag",
        "256.1.1.1/org/repo:tag",
        "123.456/org/repo:tag",
    ],
)
def test_image_has_registry_rejects_invalid_dotted_numeric_ipv4(image_name: str) -> None:
    assert image_has_registry(image_name) is False
    assert build_pull_image_name(image_name, "mirror.local") == f"mirror.local/{image_name}"
