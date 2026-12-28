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

"""OpenClaw-safe identifiers for local agents and sessions."""

from __future__ import annotations

import hashlib
import uuid

_MAX_SESSION_COMPONENT_BYTES = 200
_MAX_AGENT_ID_LENGTH = 63
_AGENT_ID_DIGEST_LENGTH = 8


def _truncate_utf8(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _bounded_session_component(safe: str, original: str) -> str:
    """Bound a sanitized component while keeping long IDs distinguishable."""
    if len(safe.encode("utf-8")) <= _MAX_SESSION_COMPONENT_BYTES:
        return safe
    digest = hashlib.sha256(original.encode("utf-8")).hexdigest()[:8]
    prefix = _truncate_utf8(
        safe, _MAX_SESSION_COMPONENT_BYTES - len(digest) - 1
    ).rstrip("-._")
    return f"{prefix}-{digest}" if prefix else digest


def safe_session_component(value: str) -> str:
    """Return a filesystem-friendly session path component."""
    chars = [char if char.isalnum() or char in "._-" else "-" for char in value]
    safe = "".join(chars).strip("-._")
    if not safe:
        return "instance"
    return _bounded_session_component(safe, value)


def _map_agent_id_component(value: str) -> str:
    chars = [
        char.lower() if char.isascii() and char.isalnum() else char if char in "_-" else "-"
        for char in value
    ]
    return "".join(chars)


def _agent_id_digest(instance_id: str) -> str:
    return hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:_AGENT_ID_DIGEST_LENGTH]


def build_openclaw_agent_id(instance_id: str) -> str:
    """Use the SWE-bench instance id as the OpenClaw local agent id.

    The readable form keeps lowercase ``[a-z0-9_-]`` ids that fit in 63
    characters unchanged. OpenClaw truncates and lowercases agent ids, so an id
    that is longer, or carries uppercase letters, would otherwise collide with
    another instance's agent and share its sandbox scope key and profile
    directory; those forms get a digest of the original id instead.
    """
    mapped = _map_agent_id_component(instance_id)
    safe = mapped.strip("-_") or "agent"
    readable = (
        len(safe) <= _MAX_AGENT_ID_LENGTH
        and len(instance_id) <= _MAX_AGENT_ID_LENGTH
        and instance_id == instance_id.lower()
        and instance_id.isascii()
        and mapped == safe
    )
    if readable:
        return safe
    suffix = _agent_id_digest(instance_id)
    prefix = safe[: _MAX_AGENT_ID_LENGTH - len(suffix) - 1].strip("-_")
    return f"{prefix}-{suffix}" if prefix else suffix


def build_openclaw_session_id(instance_id: str) -> str:
    """Create a stable-looking explicit session id for the OpenClaw local CLI."""
    return f"{safe_session_component(instance_id)}-{uuid.uuid4().hex[:8]}"
