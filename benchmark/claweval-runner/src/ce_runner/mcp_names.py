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


def _mcp_server_key(prefix: str, task_id: str) -> str:
    """Return the MCP server key for a claw-eval task, ensuring ≤ 30 chars.

    openclaw Gateway's ``sanitizeServerName`` truncates server keys longer
    than 30 characters (TOOL_NAME_MAX_PREFIX = 30), which causes
    ``tools.deny`` wildcard patterns like ``serverKey__*`` to fail matching
    actual tool names, leading to cross-session tool leakage.

    Short task_ids use a readable prefix; long ones fall back to MD5 hash.
    """
    key = f"{prefix}{task_id}"
    if len(key) <= 30:
        return key
    # Hash fallback: prefix(≤8) + md5_hex[:remainder] = 30 chars
    import hashlib
    max_hash_len = 30 - len(prefix)
    hashed = hashlib.md5(task_id.encode()).hexdigest()[:max_hash_len]
    return f"{prefix}{hashed}"


def mock_mcp_name(task_id: str) -> str:
    """Return the mock MCP server name for a claw-eval task (≤ 30 chars)."""
    return _mcp_server_key("ce-mock-", task_id)


def sandbox_mcp_name(task_id: str) -> str:
    """Return the sandbox MCP server name for a claw-eval task (≤ 30 chars)."""
    return _mcp_server_key("ce-sb-", task_id)
