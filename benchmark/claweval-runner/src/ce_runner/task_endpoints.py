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

"""Validate ``task.yaml`` ``tool_endpoints`` mappings before consumers use them."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def validate_tool_endpoints(
    task: Mapping[str, Any] | None,
    *,
    source: str = "task",
) -> list[dict[str, Any]]:
    """Return validated ``tool_endpoints`` entries for *task*.

    Missing or null values are allowed and return an empty list. Malformed
    shapes raise ValueError with the task source instead of failing later with
    TypeError or AttributeError while indexing endpoints or shifting URLs.
    """
    if not isinstance(task, Mapping):
        return []
    raw = task.get("tool_endpoints")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(
            f"{source}: task 'tool_endpoints' must be a list when provided, "
            f"got {type(raw).__name__}"
        )
    endpoints: list[dict[str, Any]] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise ValueError(
                f"{source}: tool_endpoints[{index}] must be a mapping, "
                f"got {type(entry).__name__}"
            )
        name = entry.get("tool_name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(
                f"{source}: tool_endpoints[{index}] must declare a non-empty "
                "string tool_name"
            )
        url = entry.get("url")
        if url is not None and not isinstance(url, str):
            raise ValueError(
                f"{source}: tool_endpoints[{index}] url must be a string when "
                f"provided, got {type(url).__name__}"
            )
        method = entry.get("method")
        if method is not None and not isinstance(method, str):
            raise ValueError(
                f"{source}: tool_endpoints[{index}] method must be a string when "
                f"provided, got {type(method).__name__}"
            )
        endpoints.append(dict(entry))
    return endpoints
