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
import re
import uuid

from swe_runner.common.path_validation import is_windows_reserved_name

_MAX_SESSION_COMPONENT_BYTES = 200
_MAX_AGENT_ID_LENGTH = 63
_AGENT_ID_DIGEST_LENGTH = 8
_SIMPLE_ISSUE_ID = re.compile(r"[a-z0-9]+/[a-z0-9]+#[0-9]+")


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
    if is_windows_reserved_name(safe):
        # Prefixing keeps the stem before any extension away from device names.
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
        safe = f"{digest}-{safe}"
    return _bounded_session_component(safe, value)


def _map_agent_id_component(value: str) -> str:
    """Keep the readable portion that can fit in an OpenClaw agent name."""
    chars: list[str] = []
    for char in value:
        if char.isascii() and char.isalnum():
            chars.append(char.lower())
        elif chars:
            # Leading separators do not count against the prefix budget.
            chars.append("_" if char == "_" else "-")
        if len(chars) == _MAX_AGENT_ID_LENGTH:
            break
    return "".join(chars).rstrip("-_") or "agent"


def _can_use_bare_agent_id(instance_id: str, mapped: str) -> bool:
    if len(instance_id) > _MAX_AGENT_ID_LENGTH:
        return False
    if instance_id == mapped:
        return True

    # Preserve the documented owner/repo#number spelling. Allowing hyphens
    # inside either name would lose the boundary between owner and repo.
    return _SIMPLE_ISSUE_ID.fullmatch(instance_id) is not None


def _agent_id_digest(instance_id: str) -> str:
    return hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:_AGENT_ID_DIGEST_LENGTH]


def build_openclaw_agent_id(instance_id: str) -> str:
    """Derive the local agent name used for configuration and sandbox cleanup.

    Even a short lowercase id can lose information when punctuation maps
    to a hyphen. Compare the component with the original spelling before
    deciding whether the sandbox scope needs a digest.
    """
    mapped = _map_agent_id_component(instance_id)
    if _can_use_bare_agent_id(instance_id, mapped):
        return mapped

    suffix = _agent_id_digest(instance_id)
    prefix = mapped[: _MAX_AGENT_ID_LENGTH - len(suffix) - 1].rstrip("-_")
    return f"{prefix}-{suffix}"


def build_openclaw_session_id(instance_id: str) -> str:
    """Create a stable-looking explicit session id for the OpenClaw local CLI."""
    return f"{safe_session_component(instance_id)}-{uuid.uuid4().hex[:8]}"
