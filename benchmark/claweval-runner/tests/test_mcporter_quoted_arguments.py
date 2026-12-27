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

"""Virtual requests should reflect shell argument boundaries without execution."""

import json
from pathlib import Path

import pytest
from ce_runner.session_trace_converter import convert_session_to_trace


@pytest.mark.parametrize(
    ("command", "parameters"),
    [
        (
            (
                "mcporter --config run.json call 'claw-eval-demo.lookup("
                """query: "a, b: (c)", ids: ["007", "008"], ok: true)' --output json"""
            ),
            {"query": "a, b: (c)", "ids": ["007", "008"], "ok": True},
        ),
        (
            """mcporter 'claw-eval-demo.lookup({"query":"x","limit":2})'""",
            {"query": "x", "limit": 2},
        ),
        (
            """mcporter call 'claw-eval-demo.lookup(query: "first")' query:last""",
            {"query": "last"},
        ),
        (
            """mcporter call 'claw-eval-demo.lookup(query: "x")' --args '{"query":"y","n":2}'""",
            {"query": "x", "n": 2},
        ),
        (
            """mcporter call 'claw-eval-demo.lookup(query: "x")' --query y""",
            {"query": "x"},
        ),
        (
            '''mcporter call "claw-eval-demo.lookup(query: 'a, b')"''',
            {"query": "a, b"},
        ),
        (
            """mcporter call lookup --query y --args '{"query":"x"}'""",
            {"query": "x"},
        ),
        ("mcporter call lookup query:x --query y", {"query": "x"}),
        ("mcporter call 'claw-eval-demo.lookup()'", {}),
        (
            'mcporter call lookup query:"two words" limit:10',
            {"query": "two words", "limit": "10"},
        ),
        (
            "mcporter call claw-eval-demo.lookup query:'two words'",
            {"query": "two words"},
        ),
        (
            'mcporter call claw-eval-demo lookup query:"two words"',
            {"query": "two words"},
        ),
        (
            'mcporter call --config "/tmp/my config.json" lookup query:"two words"',
            {"query": "two words"},
        ),
        (
            'mcporter --config "/tmp/my config.json" call lookup query:"two words"',
            {"query": "two words"},
        ),
        (
            (
                "/bin/mcporter --root=. --log-level warn call --config=run.json "
                "claw-eval-demo.lookup --oauth-timeout 60 query:test"
            ),
            {"query": "test"},
        ),
        (
            'mcporter call lookup --config "env=local.json" query:plain',
            {"query": "plain"},
        ),
        ("mcporter --root . call lookup -- --config", {}),
        ("mcporter call --config --team.json lookup q:test", {"q": "test"}),
        ("mcporter --config --team.json call lookup q:test", {"q": "test"}),
        ("mcporter --root --team/dir call lookup q:test", {"q": "test"}),
        ("mcporter --config=--team call lookup q:test", {"q": "test"}),
        ('mcporter call "lookup" query:"two words"', {"query": "two words"}),
        (r"mcporter call lookup query:two\ words", {"query": "two words"}),
        (
            'mcporter call lookup url:"https://example.test/a?x=1&y=2" note:"one;two"',
            {"url": "https://example.test/a?x=1&y=2", "note": "one;two"},
        ),
        ("mcporter call lookup query:first && echo leaked:later", {"query": "first"}),
        ("mcporter claw-eval-demo.lookup query:help", {"query": "help"}),
        ("mcporter call claw-eval-demo.lookup --query help", {"query": "help"}),
        ("mcporter claw-eval-demo.lookup --query=help", {"query": "help"}),
        ("mcporter call lookup --name help query:ok", {"query": "ok"}),
        ("mcporter call lookup query:ok -- --help", {"query": "ok"}),
        ("mcporter claw-eval-demo.lookup -- help -h", {}),
        (
            'mcporter --config "my config.json" claw-eval-demo.lookup query:"a -h"',
            {"query": "a -h"},
        ),
        (
            "mcporter call lookup --help && mcporter call lookup query:real",
            {"query": "real"},
        ),
        ("mcporter --config help call lookup query:x", {"query": "x"}),
        ("mcporter call lookup job_id=JOB-002 --output json", {"job_id": "JOB-002"}),
        ("mcporter call lookup job_id: JOB-002", {"job_id": "JOB-002"}),
        (
            'mcporter call lookup url="https://example.test/a?x=1" note:="a=b:c"',
            {"url": "https://example.test/a?x=1", "note": "a=b:c"},
        ),
        (
            """mcporter call lookup --args '{"id":"001","tags":["a:b"],"n":2}'""",
            {"id": "001", "tags": ["a:b"], "n": 2},
        ),
        (
            """mcporter call lookup topic=now --params='{"topic":"old","ok":true}'""",
            {"topic": "now", "ok": True},
        ),
        ("""mcporter call lookup --args '[{"query":"wrong"}]'""", {}),
        ("""mcporter call lookup --args '{"query":'""", {}),
        ("mcporter call lookup -- query=positional", {}),
        (
            "/usr/bin/mcporter call --config /tmp/config.json lookup query:plain limit:2",
            {"query": "plain", "limit": "2"},
        ),
    ],
)
def test_virtual_request_keeps_shell_parameters(
    tmp_path: Path, command: str, parameters: dict[str, object]
) -> None:
    dispatches = _dispatches(tmp_path, command)
    virtual = [event for event in dispatches if event["tool_name"] == "lookup"]
    assert len(virtual) == 1
    assert virtual[0]["request_body"] == parameters
    assert virtual[0]["endpoint_url"] == "http://localhost:9000/lookup"
    assert virtual[0]["response_body"] == "found"
    assert virtual[0]["response_status"] == 200


@pytest.mark.parametrize(
    "command",
    [
        'echo "mcporter call lookup query:invented"',
        "echo data > mcporter call lookup query:invented",
        'mcporter call lookup query:"unterminated',
        "mcporter call missing query:ignored",
        "mcporter call lookup --help",
        "mcporter call claw-eval-demo.lookup -h",
        "mcporter call claw-eval-demo lookup help",
        "mcporter call lookup query:x --help",
        "mcporter call lookup --query help --help",
        "mcporter call lookup --query --help",
        "mcporter call lookup --query=ok help",
        "mcporter call lookup --raw help",
        "mcporter call lookup --no-coerce help",
        "mcporter claw-eval-demo.lookup --help",
        "mcporter claw-eval-demo lookup",
        "mcporter list claw-eval-demo.lookup",
        "mcporter call 'claw-eval-demo.lookup(query: missing)'",
        "mcporter call 'claw-eval-demo.lookup(query: 1, broken)'",
        "mcporter call 'claw-eval-demo.lookup(query: fn())'",
        """mcporter 'claw-eval-demo.lookup("positional")'""",
        "mcporter 'claw-eval-demo.lookup()' --help",
        "mcporter 'claw-eval-demo.unknown()'",
        "mcporter call 'claw-eval-demo.lookup()' --tool missing",
        "mcporter call 'claw-eval-demo.lookup()' --server other",
        "mcporter call 'lookup()'",
        "mcporter call 'other.lookup()'",
        "mcporter call 'claw-eval-demo.lookup(query: NaN)'",
        r"""mcporter call 'claw-eval-demo.lookup(query: "\ud800")'""",
        "mcporter other.lookup",
        "mcporter claw-eval-demo.unknown",
        "mcporter lookup",
        "echo mcporter claw-eval-demo.lookup",
        "mcporter call --config",
        "mcporter --config x list lookup",
        "mcporter --config= call lookup",
        "mcporter --root --config x call lookup",
        "mcporter --config -- call lookup",
        "mcporter --config --team call lookup",
        "mcporter call --config --team=x lookup",
        "mcporter call --config -v=1 lookup",
        "mcporter --unknown x call lookup",
        "mcporter --config run.json && call lookup",
        "echo mcporter --config run.json call lookup",
        "printf lookup",
    ],
)
def test_unrecognized_commands_keep_only_original_exec_dispatch(
    tmp_path: Path, command: str
) -> None:
    dispatches = _dispatches(tmp_path, command)
    assert len(dispatches) == 1
    assert dispatches[0]["tool_name"] == "exec"


@pytest.mark.parametrize(
    ("command", "details", "expected"),
    [
        (
            "mcporter --config=run.json call lookup",
            {"status": "completed", "exitCode": 1},
            500,
        ),
        ("mcporter call 'claw-eval-demo.lookup()'", {"status": "failed"}, 500),
        ("mcporter claw-eval-demo.lookup", {"status": "failed"}, 500),
        ("mcporter call lookup;", {"status": "completed", "exitCode": 1}, 500),
        ('mcporter call lookup query:"two\nlines"', {"status": "failed"}, 500),
        ("mcporter call lookup&&(exit 1)", {"status": "completed", "exitCode": 1}, 200),
        ("mcporter call lookup;(exit 1)", {"status": "completed", "exitCode": 1}, 200),
        (
            "mcporter call lookup 2>/dev/null",
            {"status": "completed", "exitCode": 1},
            500,
        ),
        (
            "/bin/mcporter call --config config.json lookup",
            {"status": "failed", "exitCode": 127},
            500,
        ),
        ("mcporter call lookup", {"status": "failed", "exitCode": None}, 500),
        ("mcporter call lookup", {"status": "completed", "exitCode": 0}, 200),
        ("mcporter call lookup", {"status": "completed", "exitCode": True}, 200),
        ("mcporter call lookup", None, 200),
        ("mcporter call lookup && false", {"status": "completed", "exitCode": 1}, 200),
        ("false && mcporter call lookup", {"status": "completed", "exitCode": 1}, 200),
        ("mcporter call lookup\nfalse", {"status": "completed", "exitCode": 1}, 200),
    ],
)
def test_only_standalone_calls_inherit_exec_failure(tmp_path, command, details, expected):
    events = _dispatches(tmp_path, command, details=details)
    assert {event["tool_name"]: event["response_status"] for event in events} == {
        "exec": 200,
        "lookup": expected,
    }


def _dispatches(tmp_path: Path, command: str, *, details=None) -> list[dict]:
    session = tmp_path / "session.jsonl"
    events = [
        {
            "type": "message",
            "timestamp": "2026-01-01T10:00:00Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "toolCall",
                        "id": "exec-1",
                        "name": "exec",
                        "arguments": {"command": command},
                    }
                ],
            },
        },
        {
            "type": "message",
            "timestamp": "2026-01-01T10:00:01Z",
            "message": {
                "role": "toolResult",
                "toolCallId": "exec-1",
                "details": details,
                "content": [{"type": "text", "text": "found"}],
            },
        },
    ]
    session.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    output = tmp_path / "trace.jsonl"
    task = {
        "task_id": "T001",
        "tools": [{"name": "lookup"}],
        "tool_endpoints": [
            {"tool_name": "lookup", "url": "http://localhost:9000/lookup"}
        ],
    }
    convert_session_to_trace(str(session), task, str(output), preloaded_audit_data={})
    return [
        event
        for line in output.read_text(encoding="utf-8").splitlines()
        if (event := json.loads(line))["type"] == "tool_dispatch"
    ]
