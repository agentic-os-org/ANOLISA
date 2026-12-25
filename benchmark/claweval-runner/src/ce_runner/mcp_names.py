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

"""Task-scoped server names shared by tool injection and offline replay."""

import hashlib
import re

_MAX_SERVER_KEY_LEN = 30
_UNSAFE_TASK_ID_RE = re.compile(r"[^A-Za-z0-9_-]")


def _sanitized_task_id(task_id: str) -> str:
    """Return the task_id fragment openclaw's sanitizeServerName would keep.

    Truncation to 30 characters is handled by the caller; the gateway's
    case-insensitive dedupe suffix is not modeled.
    """
    cleaned = _UNSAFE_TASK_ID_RE.sub("-", task_id.strip())
    return cleaned or "mcp"


def _mcp_server_key(prefix: str, task_id: str) -> str:
    """Return the MCP server key for a claw-eval task, ensuring ≤ 30 chars.

    openclaw Gateway's ``sanitizeServerName`` truncates server keys longer
    than 30 characters (TOOL_NAME_MAX_PREFIX = 30) and replaces characters
    outside ``[A-Za-z0-9_-]`` with ``-``, which causes ``tools.deny``
    wildcard patterns like ``serverKey__*`` to fail matching actual tool
    names, leading to cross-session tool leakage.

    Short task_ids use a readable prefix; long or non-alphanumeric task_ids
    fall back to MD5 hash so the key matches the gateway's sanitized name.
    """
    if not isinstance(task_id, str):
        raise TypeError(f"task_id must be a string, got {type(task_id).__name__}")
    key = f"{prefix}{task_id}"
    if len(key) <= _MAX_SERVER_KEY_LEN and _sanitized_task_id(task_id) == task_id:
        return key
    # Hash fallback: prefix(≤8) + md5_hex[:remainder] = 30 chars
    max_hash_len = _MAX_SERVER_KEY_LEN - len(prefix)
    hashed = hashlib.md5(task_id.encode(), usedforsecurity=False).hexdigest()[
        :max_hash_len
    ]
    return f"{prefix}{hashed}"


def mock_mcp_name(task_id: str) -> str:
    """Return the mock MCP server name for a claw-eval task (≤ 30 chars)."""
    return _mcp_server_key("ce-mock-", task_id)


def sandbox_mcp_name(task_id: str) -> str:
    """Return the sandbox MCP server name for a claw-eval task (≤ 30 chars)."""
    return _mcp_server_key("ce-sb-", task_id)
