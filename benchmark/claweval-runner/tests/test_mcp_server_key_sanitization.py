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

"""Regression tests for gateway-safe MCP server keys on non-alphanumeric task IDs.

openclaw's ``sanitizeServerName`` rewrites every character outside
``[A-Za-z0-9_-]`` to ``-`` before exposing ``<serverKey>__<toolName>``.
ce-runner must derive keys that survive that rewrite, otherwise its allow and
deny patterns stop matching the gateway's tool names.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from ce_runner.mcp_names import mock_mcp_name, sandbox_mcp_name
from tests.test_mcp_server_key_truncation import sanitize_server_name

TOOL_NAME_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]")


UNSAFE_TASK_IDS = [
    "M084_v2.1-alpha",
    "T001 demo",
    "T001@home",
    "T001+plus",
    "任务001",
]


@pytest.mark.parametrize("task_id", UNSAFE_TASK_IDS)
@pytest.mark.parametrize(
    ("func", "prefix"),
    [(mock_mcp_name, "ce-mock-"), (sandbox_mcp_name, "ce-sb-")],
)
def test_unsafe_task_ids_match_gateway_sanitized_name(func, prefix, task_id):
    key = func(task_id)
    assert len(key) <= 30
    assert sanitize_server_name(key) == key
    assert TOOL_NAME_SAFE_RE.search(key) is None
    assert key != f"{prefix}{task_id}"


@pytest.mark.parametrize(
    "task_id",
    ["T001", "T002_demo", "M084_v2-1-alpha", "T001zh_email_triage"],
)
def test_safe_task_ids_keep_readable_keys(task_id):
    assert mock_mcp_name(task_id) == f"ce-mock-{task_id}"
    assert sandbox_mcp_name(task_id) == f"ce-sb-{task_id}"


def test_length_boundary_stays_readable_only_for_safe_ids():
    safe_mock = "A" * 22
    safe_sandbox = "A" * 24
    assert mock_mcp_name(safe_mock) == f"ce-mock-{safe_mock}"
    assert sandbox_mcp_name(safe_sandbox) == f"ce-sb-{safe_sandbox}"
    assert len(mock_mcp_name(safe_mock)) == 30
    assert len(sandbox_mcp_name(safe_sandbox)) == 30

    long_mock = "A" * 23
    long_sandbox = "A" * 25
    assert mock_mcp_name(long_mock) == (
        "ce-mock-" + hashlib.md5(long_mock.encode()).hexdigest()[:22]
    )
    assert sandbox_mcp_name(long_sandbox) == (
        "ce-sb-" + hashlib.md5(long_sandbox.encode()).hexdigest()[:24]
    )
    unsafe_short = "A" * 21 + "."
    assert mock_mcp_name(unsafe_short) == (
        "ce-mock-" + hashlib.md5(unsafe_short.encode()).hexdigest()[:22]
    )


def test_distinct_unsafe_ids_do_not_collide_after_sanitization():
    dotted = "T001.a"
    hyphenated = "T001-a"
    assert sanitize_server_name(f"ce-mock-{dotted}") == sanitize_server_name(
        f"ce-mock-{hyphenated}"
    )
    assert mock_mcp_name(dotted) != mock_mcp_name(hyphenated)
    assert mock_mcp_name(hyphenated) == "ce-mock-T001-a"
    assert sanitize_server_name(mock_mcp_name(dotted)) == mock_mcp_name(dotted)


def test_hash_fallback_is_deterministic_and_prefix_scoped():
    task_id = "M084_v2.1-alpha"
    expected_mock = "ce-mock-" + hashlib.md5(task_id.encode()).hexdigest()[:22]
    expected_sandbox = "ce-sb-" + hashlib.md5(task_id.encode()).hexdigest()[:24]
    assert mock_mcp_name(task_id) == expected_mock
    assert mock_mcp_name(task_id) == expected_mock
    assert sandbox_mcp_name(task_id) == expected_sandbox
    assert mock_mcp_name(task_id) != sandbox_mcp_name(task_id)


def test_long_unsafe_task_id_still_hashes_to_gateway_safe_key():
    task_id = "T093_pinbench.email_triage_report"
    assert len(task_id) > 22
    key = mock_mcp_name(task_id)
    assert key == "ce-mock-" + hashlib.md5(task_id.encode()).hexdigest()[:22]
    assert sanitize_server_name(key) == key


def test_tool_injector_writes_gateway_stable_server_keys(tmp_path):
    from ce_runner.tool_injector import ToolInjector

    config_path = tmp_path / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "agents": {"defaults": {"maxConcurrent": 4}, "list": []},
                "mcp": {"servers": {}},
                "gateway": {"port": 18789},
            }
        ),
        encoding="utf-8",
    )
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text(
        "task_id: M084_v2.1-alpha\n"
        "services:\n"
        "  - name: calendar\n"
        "    port: 5001\n"
        "    health_check: http://localhost:5001/health\n"
        "tools:\n"
        "  - calendar_list_events\n",
        encoding="utf-8",
    )
    injector = ToolInjector(str(config_path))
    with patch("ce_runner.tool_injector.subprocess.run"):
        ctx = injector.configure(
            str(task_yaml),
            port_offset=0,
            sandbox_url="http://localhost:20000",
        )

    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert ctx.mcp_name == mock_mcp_name("M084_v2.1-alpha")
    assert ctx.sandbox_mcp_name == sandbox_mcp_name("M084_v2.1-alpha")
    assert ctx.mcp_name in config["mcp"]["servers"]
    assert ctx.sandbox_mcp_name in config["mcp"]["servers"]
    assert sanitize_server_name(ctx.mcp_name) == ctx.mcp_name
    assert sanitize_server_name(ctx.sandbox_mcp_name) == ctx.sandbox_mcp_name

    agent = config["agents"]["list"][0]
    assert f"{ctx.mcp_name}__calendar_list_events" in agent["tools"]["allow"]
    assert f"{ctx.sandbox_mcp_name}__Bash" in agent["tools"]["allow"]


INVALID_TASK_IDS = [
    " T001 ",
    "\tT001",
    "T001\n",
    "T001\tT002",
    "T001\x00",
    "",
    "\ufeffT001",
]


@pytest.mark.parametrize("task_id", INVALID_TASK_IDS)
@pytest.mark.parametrize(
    ("func", "prefix", "hash_len"),
    [(mock_mcp_name, "ce-mock-", 22), (sandbox_mcp_name, "ce-sb-", 24)],
)
def test_invalid_task_ids_are_not_laundered_into_readable_keys(
    func, prefix, hash_len, task_id
):
    key = func(task_id)
    assert len(key) <= 30
    assert sanitize_server_name(key) == key
    assert TOOL_NAME_SAFE_RE.search(key) is None
    assert key != f"{prefix}{task_id}"
    digest = hashlib.md5(task_id.encode(), usedforsecurity=False).hexdigest()
    assert key == prefix + digest[:hash_len]


@pytest.mark.parametrize("task_id", [None, 123, b"T001", ["T001"]])
def test_non_string_task_ids_are_rejected(task_id):
    with pytest.raises(TypeError, match="task_id must be a string"):
        mock_mcp_name(task_id)
    with pytest.raises(TypeError, match="task_id must be a string"):
        sandbox_mcp_name(task_id)


def _stub_claw_eval(monkeypatch):
    for name, attrs in {
        "claw_eval": {},
        "claw_eval.config": {
            "SandboxConfig": lambda image: SimpleNamespace(image=image)
        },
        "claw_eval.models": {},
        "claw_eval.models.task": {
            "TaskDefinition": SimpleNamespace(from_yaml=lambda path: path)
        },
        "claw_eval.runner": {},
        "claw_eval.runner.sandbox_runner": {"SandboxRunner": lambda config: config},
    }.items():
        module = ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)


def test_setup_parallel_workers_uses_gateway_stable_keys_in_allow_and_deny(
    tmp_path, monkeypatch
):
    from ce_runner import tool_injector
    from ce_runner.tool_injector import ToolInjector

    _stub_claw_eval(monkeypatch)
    monkeypatch.setattr(tool_injector, "init_config_defaults", lambda _path=None: None)
    config_path = tmp_path / "openclaw.json"
    config_path.write_text(
        json.dumps(
            {
                "agents": {"defaults": {"maxConcurrent": 4}, "list": []},
                "mcp": {"servers": {}},
                "gateway": {"port": 18789},
            }
        ),
        encoding="utf-8",
    )
    task_a = tmp_path / "a.yaml"
    task_a.write_text(
        "task_id: T001.a\ntools:\n  - calendar_list_events\n", encoding="utf-8"
    )
    task_b = tmp_path / "b.yaml"
    task_b.write_text("task_id: T002.b\ntools:\n  - mail_list\n", encoding="utf-8")

    ToolInjector(str(config_path)).setup_parallel_workers(
        [str(task_a), str(task_b)], parallel=2
    )

    config = json.loads(config_path.read_text(encoding="utf-8"))
    mock_a = mock_mcp_name("T001.a")
    sb_a = sandbox_mcp_name("T001.a")
    mock_b = mock_mcp_name("T002.b")
    sb_b = sandbox_mcp_name("T002.b")
    for key in (mock_a, sb_a, mock_b, sb_b):
        assert key in config["mcp"]["servers"]
        assert sanitize_server_name(key) == key
    assert "ce-mock-T001.a" not in config["mcp"]["servers"]
    assert "ce-sb-T001.a" not in config["mcp"]["servers"]

    agents = {agent["id"]: agent for agent in config["agents"]["list"]}
    agent_a = agents["claweval-t001.a"]
    assert f"{mock_a}__calendar_list_events" in agent_a["tools"]["allow"]
    assert f"{sb_a}__Bash" in agent_a["tools"]["allow"]
    assert f"{mock_b}__*" in agent_a["tools"]["deny"]
    assert f"{sb_b}__*" in agent_a["tools"]["deny"]
    assert f"{mock_a}__*" not in agent_a["tools"]["deny"]
    assert f"{sb_a}__*" not in agent_a["tools"]["deny"]
