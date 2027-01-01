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

"""Regression tests for uppercase single-label registry components in Docker refs."""

from __future__ import annotations

import pytest

from swe_runner.run.workspace.docker_refs import (
    build_pull_image_name,
    image_has_registry,
)


@pytest.mark.parametrize(
    "image_name",
    [
        "Example/repo:tag",
        "LOCALHOST/repo:tag",
        "MyRegistry/ns/repo:1.0",
        "UPPER/repo",
        "Example.com/repo:tag",
        "Example:5000/repo:tag",
        "[::1]:5000/repo:tag",
        "Registry-1/repo:tag",
        "REG123/repo",
        "123ABC/repo",
        "A/repo",
    ],
)
def test_image_has_registry_accepts_uppercase_registry(image_name: str) -> None:
    assert image_has_registry(image_name) is True


@pytest.mark.parametrize(
    "image_name",
    [
        "example/repo:tag",
        "myregistry/ns/repo:1.0",
        "swebench/repo:tag",
        "Example_/repo:tag",
        "Bad Host/repo:tag",
        "Éxample/repo:tag",
        "Bad_Host/repo:tag",
        "Bad..Host/repo:tag",
        "-Bad/repo:tag",
        "Bad-/repo:tag",
        "Example",
        "Example/",
        "Example///",
        "Example\n/repo:tag",
        "Example\t/repo:tag",
        "Example\x00/repo:tag",
    ],
)
def test_image_has_registry_rejects_lowercase_namespaces_and_invalid_hosts(image_name: str) -> None:
    assert image_has_registry(image_name) is False


@pytest.mark.parametrize(
    ("image_name", "pull_registry", "expected"),
    [
        ("Example/repo:tag", "mirror.local", "mirror.local/repo:tag"),
        ("LOCALHOST/repo:tag", "mirror.local", "mirror.local/repo:tag"),
        ("MyRegistry/ns/repo:1.0", "mirror.local", "mirror.local/ns/repo:1.0"),
        ("MyRegistry/ns/repo:1.0", "mirror.local/cache", "mirror.local/cache/ns/repo:1.0"),
        ("Example/ns/repo:tag", "mirror.local/ns", "mirror.local/ns/repo:tag"),
        ("Example/ns", "mirror.local/ns", "mirror.local/ns"),
        ("Example/ns2/repo:tag", "mirror.local/ns", "mirror.local/ns/ns2/repo:tag"),
        ("Example/other/repo:tag", "mirror.local/ns", "mirror.local/ns/other/repo:tag"),
        ("Example/ns/repo:tag", "mirror.local/ns/", "mirror.local/ns/repo:tag"),
        ("Example/team/sub/repo:1.0", "mirror.local/cache", "mirror.local/cache/team/sub/repo:1.0"),
        ("Example/repo:tag", "mirror.local:5000", "mirror.local:5000/repo:tag"),
        ("Example/repo:tag", "[::1]:5000", "[::1]:5000/repo:tag"),
        ("Example/repo:tag@sha256:abc", "mirror.local", "mirror.local/repo:tag@sha256:abc"),
        ("Example.com/repo:tag", "Example.com", "Example.com/repo:tag"),
        ("Example.com/repo:tag", "Example.com/", "Example.com/repo:tag"),
        ("mirror.local/Example/repo:tag", "mirror.local", "mirror.local/Example/repo:tag"),
        ("Example/repo:tag", None, "Example/repo:tag"),
        ("Example/repo:tag", "   ", "Example/repo:tag"),
        ("example/repo:tag", "mirror.local", "mirror.local/example/repo:tag"),
        ("swebench/repo:tag", "mirror.local", "mirror.local/swebench/repo:tag"),
        ("Example_/repo:tag", "mirror.local", "mirror.local/Example_/repo:tag"),
        ("Éxample/repo:tag", "mirror.local", "mirror.local/Éxample/repo:tag"),
        ("Example.com/repo:tag", "mirror.local", "mirror.local/repo:tag"),
        ("Example:5000/repo:tag", "mirror.local", "mirror.local/repo:tag"),
        ("[::1]:5000/repo:tag", "mirror.local", "mirror.local/repo:tag"),
    ],
)
def test_build_pull_image_name_strips_uppercase_registry(
    image_name: str,
    pull_registry: str | None,
    expected: str,
) -> None:
    assert build_pull_image_name(image_name, pull_registry) == expected


def test_build_pull_image_name_rejects_internal_whitespace_in_repository() -> None:
    with pytest.raises(ValueError, match="internal whitespace"):
        build_pull_image_name("Bad Host/repo:tag", "mirror.local")
