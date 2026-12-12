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


def _require_non_empty_id(value: str, label: str = "instance_id") -> str:
    """Validate that *value* is a non-empty, non-whitespace identifier."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def safe_docker_name(name: str) -> str:
    """Sanitize *name* so it is a valid Docker container name."""
    _require_non_empty_id(name, "Docker name")
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", name)
    if not safe[0].isalnum():
        safe = "s" + safe
    return safe


def default_work_dir(instance_id: str) -> Path:
    """Return the default host work directory for an instance."""
    _require_non_empty_id(instance_id, "instance_id")
    safe_instance_id = re.sub(r"[^A-Za-z0-9._-]", "_", instance_id)
    return Path(f"/tmp/swebench_work_{safe_instance_id}")


def default_workspace_root(instance_id: str) -> Path:
    """Return the default host workspace root for an instance."""
    return default_work_dir(instance_id)


def get_docker_image_name(instance: SWEInstance) -> str:
    """Derive the Docker image name for a SWE-bench instance."""
    if instance.image_name and instance.image_name.strip():
        return instance.image_name.strip()
    if instance.docker_image and instance.docker_image.strip():
        return instance.docker_image.strip()
    _require_non_empty_id(instance.instance_id, "instance_id")
    docker_compatible_id = instance.instance_id.strip().replace("__", "_1776_")
    return f"swebench/sweb.eval.x86_64.{docker_compatible_id}:latest".lower()


def _is_valid_port(port: str) -> bool:
    return port.isascii() and port.isdigit() and 1 <= int(port) <= 65535


def image_has_registry(image_name: str) -> bool:
    """Return whether an image name starts with an explicit registry component."""
    normalized = image_name.strip()
    if "/" not in normalized:
        return False
    first_component, repository = normalized.split("/", 1)
    if (
        not first_component
        or not repository.strip()
        or any(ch.isspace() for ch in first_component)
        or not first_component.strip(".")
        or "@" in first_component
    ):
        return False
    if first_component.startswith("["):
        end_bracket = first_component.find("]")
        if end_bracket <= 1:
            return False
        ipv6_host = first_component[1:end_bracket]
        remainder = first_component[end_bracket + 1 :]
        try:
            ipaddress.IPv6Address(ipv6_host)
        except ValueError:
            return False
        return not remainder or (remainder.startswith(":") and _is_valid_port(remainder[1:]))
    if ":" in first_component:
        host, port = first_component.split(":", 1)
        return bool(host) and bool(host.strip(".")) and ":" not in port and _is_valid_port(port)
    return "." in first_component or first_component.lower() == "localhost"


def build_pull_image_name(image_name: str, pull_registry: str | None) -> str:
    """Return the image reference used for docker pull."""
    normalized_image = image_name.strip()
    if not pull_registry:
        return normalized_image

    normalized_registry = pull_registry.strip().rstrip("/")
    if not normalized_registry or normalized_image.startswith(f"{normalized_registry}/"):
        return normalized_image

    repository = normalized_image.split("/", 1)[1] if image_has_registry(normalized_image) else normalized_image
    return f"{normalized_registry}/{repository}"
