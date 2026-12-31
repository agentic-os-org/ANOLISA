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

"""Compound-command coverage for OpenClaw tokenless RTK evidence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from swe_runner.agents.openclaw.tokenless_evidence import (
    _accumulate_session_items,
    _is_rtk_command,
    write_tokenless_evidence,
)


def _make_profile(tmp_path: Path, commands: list[str]) -> dict[str, str]:
    profile_dir = tmp_path / "profile"
    workspace_root = tmp_path / "workspace"
    config_path = profile_dir / "openclaw.json"
    sessions_dir = profile_dir / "agents" / "case-1" / "sessions"
    extension_dir = profile_dir / "extensions" / "tokenless"
    tokenless_bin = workspace_root / ".runner" / "tokenless" / "bin" / "tokenless"

    sessions_dir.mkdir(parents=True)
    extension_dir.mkdir(parents=True)
    tokenless_bin.parent.mkdir(parents=True)

    config_path.write_text(
        json.dumps({"plugins": {"entries": {"tokenless": {"enabled": True}}}}),
        encoding="utf-8",
    )
    (extension_dir / "openclaw.plugin.json").write_text(json.dumps({"id": "tokenless"}), encoding="utf-8")
    tokenless_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    events = [
        {
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "toolCall", "name": "exec", "arguments": {"command": command}}
                ],
            }
        }
        for command in commands
    ]
    (sessions_dir / "session-1.jsonl").write_text(
        "\n".join(json.dumps(event) for event in events) + "\n",
        encoding="utf-8",
    )
    (sessions_dir / "session-1.trajectory.jsonl").write_text(
        json.dumps(
            {
                "type": "trace.metadata",
                "data": {
                    "plugins": {
                        "importedRuntimePluginIds": ["tokenless"],
                        "entries": [
                            {
                                "id": "tokenless",
                                "status": "loaded",
                                "activated": True,
                                "explicitlyEnabled": True,
                            }
                        ],
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return {
        "agent_id": "case-1",
        "session_id": "session-1",
        "openclaw_profile_dir": str(profile_dir),
        "openclaw_config_path": str(config_path),
        "openclaw_workspace_root": str(workspace_root),
    }


@pytest.mark.parametrize(
    "command",
    [
        "while rtk git status; do sleep 1; done",
        "while ! tokenless rtk git status; do sleep 1; done",
        "until rtk git status; do sleep 1; done",
        "while rtk git status\ndo\nsleep 1\ndone",
        "time rtk git status",
        "time -p tokenless rtk git status",
        "time -- rtk git status",
        "time -p -- tokenless rtk git status",
        "case $mode in fast) rtk git status;; esac",
        "check() { tokenless rtk git status; }",
        "function run { rtk git status; }",
        "function run { tokenless rtk git status; }",
        "function run {\n  tokenless rtk git status\n}",
    ],
)
def test_compound_command_rtk_call_marks_strong_evidence(tmp_path: Path, command: str) -> None:
    metadata = _make_profile(tmp_path, [command])

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        raw_output="",
    )

    assert updates["openclaw_tokenless_exec_tool_calls"] == "1"
    assert updates["openclaw_tokenless_hook_seen"] == "true"
    assert updates["openclaw_tokenless_evidence_strong"] == "true"
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["session"]["rtk_command_count"] == 1
    assert evidence["reasons"]["hook_seen"] is True


@pytest.mark.parametrize(
    "command",
    [
        'while read -r rtk; do echo "$rtk"; done',
        "while [ -f tokenless ]; do break; done",
        "until [ -f rtk ]; do sleep 1; done",
        "time echo tokenless rtk git status",
        "time -p echo rtk",
        "time -v tokenless rtk git status",
        "time -p -p tokenless rtk git status",
        "time -- -p tokenless rtk git status",
        "case rtk in a) echo hi;; esac",
        "case $mode in tokenless) echo rtk;; esac",
        "check() { echo tokenless rtk git status; }",
        "function run { echo tokenless rtk git status; }",
        "function rtk { echo hi; }",
        "function show { echo rtk; }",
    ],
)
def test_compound_command_without_rtk_keeps_weak_evidence(tmp_path: Path, command: str) -> None:
    metadata = _make_profile(tmp_path, [command])

    updates = write_tokenless_evidence(
        output_dir=tmp_path / "run",
        instance_id="case-1",
        metadata=metadata,
        raw_output="",
    )

    assert updates["openclaw_tokenless_exec_tool_calls"] == "1"
    assert updates["openclaw_tokenless_hook_seen"] == "false"
    assert updates["openclaw_tokenless_evidence_strong"] == "false"
    evidence = json.loads(Path(updates["openclaw_tokenless_evidence_path"]).read_text(encoding="utf-8"))
    assert evidence["session"]["rtk_command_count"] == 0


def test_time_keyword_accepts_only_one_dash_p_and_one_option_separator() -> None:
    assert _is_rtk_command("time -p rtk git status") is True
    assert _is_rtk_command("time -p -- rtk git status") is True
    assert _is_rtk_command("time -p -p rtk git status") is False
    assert _is_rtk_command("time -- -p rtk git status") is False
    assert _is_rtk_command("time -- -- rtk git status") is False
    assert _is_rtk_command("time") is False
    assert _is_rtk_command("time -p") is False


def test_function_keyword_bodies_are_scanned() -> None:
    assert _is_rtk_command("function run { rtk git status; }") is True
    assert _is_rtk_command("function run() { tokenless rtk git status; }") is True
    assert _is_rtk_command("function run { echo rtk; }") is False
    assert _is_rtk_command("function rtk { echo hi; }") is False
    assert _is_rtk_command("function run") is False


def test_accumulate_session_items_counts_rtk_inside_compound_commands() -> None:
    items = [
        {
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "toolCall",
                        "name": "exec",
                        "arguments": {"command": "while rtk git status; do sleep 1; done"},
                    }
                ],
            }
        },
        {"message": {"role": "toolResult", "content": [{"type": "text", "text": "ok"}]}},
        {
            "message": {
                "role": "assistant",
                "content": [{"type": "toolCall", "name": "read", "arguments": {"path": "README.md"}}],
            }
        },
        {
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "toolCall",
                        "name": "exec",
                        "arguments": {"command": "time -p tokenless rtk pytest -q"},
                    }
                ],
            }
        },
        {
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "toolCall",
                        "name": "exec",
                        "arguments": {"command": "case $x in a) echo rtk;; esac"},
                    }
                ],
            }
        },
    ]
    summary: dict[str, object] = {}

    _accumulate_session_items(summary, items)

    assert summary["line_count"] == 5
    assert summary["tool_call_count"] == 4
    assert summary["exec_tool_call_count"] == 3
    assert summary["tool_result_count"] == 1
    assert summary["rtk_command_count"] == 2
    assert summary["sample_exec_commands"] == [
        "while rtk git status; do sleep 1; done",
        "time -p tokenless rtk pytest -q",
        "case $x in a) echo rtk;; esac",
    ]
