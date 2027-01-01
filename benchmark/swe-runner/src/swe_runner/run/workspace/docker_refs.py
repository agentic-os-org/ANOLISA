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

"""Docker naming and image reference helpers."""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path

from swe_runner.common.models import SWEInstance
from swe_runner.common.path_validation import has_control_chars

_DOMAIN_LABEL_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\Z")
_WHITESPACE_RE = re.compile(r"\s")
_ASCII_WHITESPACE_TABLE = str.maketrans("", "", "\t\n\r\v\f")


def _has_disallowed_control_chars(value: str) -> bool:
    return has_control_chars(value.translate(_ASCII_WHITESPACE_TABLE))


def safe_docker_name(name: str) -> str:
    """Sanitize *name* so it is a valid non-empty Docker container name."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", name)
    if not safe:
        return "s"
    if not safe[0].isalnum():
        safe = "s" + safe
    return safe


def default_work_dir(instance_id: str) -> Path:
    """Return the default host work directory for an instance."""
    safe_instance_id = re.sub(r"[^A-Za-z0-9._-]", "_", instance_id)
    return Path(f"/tmp/swebench_work_{safe_instance_id}")


def default_workspace_root(instance_id: str) -> Path:
    """Return the default host workspace root for an instance."""
    return default_work_dir(instance_id)


def normalize_image_name(image_name: str) -> str:
    """Trim surrounding padding without accepting whitespace inside a Docker reference."""
    if _has_disallowed_control_chars(image_name):
        raise ValueError("Docker image name must not contain control characters")
    image = image_name.strip()
    if _WHITESPACE_RE.search(image):
        raise ValueError("Docker image name must not contain internal whitespace")
    return image


def get_docker_image_name(instance: SWEInstance) -> str:
    """Derive the Docker image name for a SWE-bench instance."""
    for value in (instance.image_name, instance.docker_image):
        if image := normalize_image_name(value or ""):
            return image
    docker_compatible_id = instance.instance_id.replace("__", "_1776_")
    return normalize_image_name(f"swebench/sweb.eval.x86_64.{docker_compatible_id}:latest".lower())


def _is_valid_port(port_part: str) -> bool:
    """Return whether *port_part* is a canonical ASCII decimal TCP port (1..65535)."""
    return (
        1 <= len(port_part) <= 5
        and not port_part.startswith("0")
        and port_part.isascii()
        and port_part.isdigit()
        and 1 <= int(port_part) <= 65535
    )


def _is_valid_registry_host(host: str) -> bool:
    if not host or host in (".", ".."):
        return False
    if host == "localhost":
        return True
    if host.startswith("[") and host.endswith("]"):
        inner = host[1:-1]
        if not inner or "%" in inner:
            return False
        try:
            ipaddress.IPv6Address(inner)
        except ValueError:
            return False
        return True
    if "." not in host:
        return bool(_DOMAIN_LABEL_RE.match(host))
    labels = host.split(".")
    if not all(bool(_DOMAIN_LABEL_RE.match(label)) for label in labels):
        return False
    if len(labels) > 1 and all(label.isdigit() for label in labels):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
    return True


def _is_explicit_registry_component(first_component: str) -> bool:
    """Return whether *first_component* names an explicit Docker registry host."""
    if not first_component or first_component in (".", ".."):
        return False

    if first_component.startswith("["):
        bracket_end = first_component.find("]")
        if bracket_end == -1:
            return False
        host_part = first_component[: bracket_end + 1]
        rest = first_component[bracket_end + 1 :]
        if not rest:
            return _is_valid_registry_host(host_part)
        if not rest.startswith(":"):
            return False
        return _is_valid_registry_host(host_part) and _is_valid_port(rest[1:])

    if ":" in first_component:
        if first_component.count(":") != 1:
            return False
        host_part, port_part = first_component.split(":", 1)
        return _is_valid_port(port_part) and _is_valid_registry_host(host_part)

    if first_component.lower() == "localhost" or "." in first_component or any(ch.isupper() for ch in first_component):
        return _is_valid_registry_host(first_component)
    return False


def image_has_registry(image_name: str) -> bool:
    """Return whether an image name starts with a valid explicit registry component."""
    if _has_disallowed_control_chars(image_name):
        return False
    stripped = image_name.strip()
    if "/" not in stripped or _WHITESPACE_RE.search(stripped):
        return False
    first_component, remainder = stripped.split("/", 1)
    if not remainder.strip("/"):
        return False
    return _is_explicit_registry_component(first_component)


def build_pull_image_name(image_name: str, pull_registry: str | None) -> str:
    """Return the image reference used for docker pull."""
    image = normalize_image_name(image_name)
    if pull_registry and _has_disallowed_control_chars(pull_registry):
        raise ValueError("Docker pull registry must not contain control characters")
    if not image or not pull_registry:
        return image

    normalized_registry = pull_registry.strip().strip("/")
    if not normalized_registry:
        return image
    if _WHITESPACE_RE.search(normalized_registry):
        raise ValueError("Docker pull registry must not contain whitespace")

    if image.startswith(f"{normalized_registry}/"):
        return image

    repository = image.split("/", 1)[1] if image_has_registry(image) else image
    registry_parts = normalized_registry.split("/", 1)
    if len(registry_parts) == 2:
        registry_host, registry_prefix = registry_parts
        if repository == registry_prefix or repository.startswith(f"{registry_prefix}/"):
            return f"{registry_host}/{repository}"
    return f"{normalized_registry}/{repository}"
