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
            "mcporter call --server claw-eval-demo --tool lookup query:test",
            {"query": "test"},
        ),
        (
            "mcporter call --tool=lookup --query help --mcp=claw-eval-demo",
            {"query": "help"},
        ),
        (
            """mcporter call --args '{"id":3}' --server claw-eval-demo lookup""",
            {"id": 3},
        ),
        (
            "mcporter call claw-eval-demo --tool lookup --query 'two words'",
            {"query": "two words"},
        ),
        ("mcporter call --output json claw-eval-demo.lookup query:x", {"query": "x"}),
        ("mcporter call --raw claw-eval-demo --timeout 30 lookup", {}),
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
    "arguments",
    [
        """'recipients:["Li Ming", "007"]'""",
        """--recipients '["Li Ming", "007"]'""",
        """--args '{"recipients":["old"]}' recipients='["Li Ming", "007"]'""",
        r"""--args '{"recipients":"[\"Li Ming\",\"007\"]"}'""",
        """--args '{"recipients":["Li Ming","007"]}'""",
    ],
)
def test_mcporter_preserves_string_lists(tmp_path: Path, arguments: str) -> None:
    command = f"""mcporter call lookup {arguments} 'title:["007"]'"""
    raw, virtual = _dispatches(tmp_path, command)

    assert raw["request_body"] == {"command": command}
    assert virtual["request_body"] == {
        "recipients": ["Li Ming", "007"],
        "title": '["007"]',
    }


@pytest.mark.parametrize(
    "value", ["[bad]", "null", '{"id":"A"}', '["A",1]', '[["A"]]', r'["\ud800"]']
)
def test_mcporter_keeps_invalid_string_lists_as_text(
    tmp_path: Path, value: str
) -> None:
    command = f"mcporter call lookup 'recipients:{value}'"
    _, virtual = _dispatches(tmp_path, command)
    assert virtual["request_body"]["recipients"] == value


@pytest.mark.parametrize("field", ["unknown", "ids", "numbers"])
def test_mcporter_requires_a_string_list_schema(tmp_path: Path, field: str) -> None:
    command = f"""mcporter call lookup '{field}:["007"]'"""
    _, virtual = _dispatches(tmp_path, command)
    assert virtual["request_body"][field] == '["007"]'


@pytest.mark.parametrize(
    "command",
    [
        'echo "mcporter call lookup query:invented"',
        "echo data > mcporter call lookup query:invented",
        "echo ready # example; mcporter call lookup query:invented",
        "echo ready;# mcporter call lookup query:invented",
        'mcporter call lookup query:"unterminated',
        "mcporter call missing query:ignored",
        "mcporter call --server other --tool lookup",
        "mcporter call lookup --server other",
        "mcporter call --tool lookup",
        "mcporter call --server claw-eval-demo --tool missing",
        "mcporter call --server claw-eval-demo --tool lookup --help",
        "mcporter call --query claw-eval-demo.lookup",
        "mcporter call --server claw-eval-demo --query lookup",
        "mcporter call --server claw-eval-demo -- --tool lookup",
        "mcporter call --mcp=claw-eval-demo --tool=",
        "mcporter call --server --tool lookup",
        "mcporter call --server claw-eval-demo --query --tool lookup",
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
        "set -n\nmcporter call lookup",
        "set -eu\nmcporter call lookup | cat",
        "set -e\nexit 0\nmcporter call lookup",
        "set -eu\nmcporter call lookup\necho done",
        "set -e\ncat <<EOF\nmcporter call lookup\nEOF",
        "set -u\n# mcporter call lookup",
        "set -e\nprintf '%s' 'mcporter call lookup'",
        "set -e\n# example; mcporter call lookup",
        "# example; mcporter call lookup\necho done",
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
    "command",
    [
        "mcporter call \\\n  claw-eval-demo.lookup query:abc",
        "mcporter call claw-eval-demo.look\\\nup query:abc",
        'mcporter call lookup query:"a\\\nbc"',
        "mcporter call lookup query:a\\\nbc",
    ],
)
@pytest.mark.parametrize("exit_code, status", [(0, 200), (1, 500)])
def test_continued_call_preserves_request_and_exit_code(
    tmp_path, command, exit_code, status
):
    details = {"status": "completed", "exitCode": exit_code}
    transport, call = _dispatches(tmp_path, command, details=details)
    assert transport["request_body"]["command"] == command
    assert call["tool_name"] == "lookup"
    assert call["request_body"] == {"query": "abc"}
    assert call["response_status"] == status


@pytest.mark.parametrize(
    "setup",
    [
        "set -e\n",
        "  # don't treat this as a shell quote\n",
        "set -eu\n# read notes\n",
        "\n\tset -u -e  # setup\n",
    ],
)
@pytest.mark.parametrize("exit_code, status", [(0, 200), (1, 500)])
def test_lookup_after_shell_setup_keeps_its_exit_status(
    tmp_path, setup, exit_code, status
):
    command = setup + "/bin/mcporter call lookup 'query:two words' 2>/dev/null"
    details = {"status": "completed", "exitCode": exit_code}
    raw, call = _dispatches(tmp_path, command, details=details)
    assert raw["request_body"] == {"command": command}
    assert raw["mcporter_transport_for"] == call["tool_use_id"]
    assert call["request_body"] == {"query": "two words"}
    assert call["response_status"] == status


@pytest.mark.parametrize(
    ("argument", "value"),
    [
        ("one", "one"),
        ("one#two", "one#two"),
        ("'one # two'", "one # two"),
        ('"one # two"', "one # two"),
        (r"\#one", "#one"),
        (r"one\ #two", "one #two"),
        ("one\\\n#two", "one#two"),
    ],
)
def test_comment_cannot_change_a_lookup(tmp_path, argument, value):
    command = f"mcporter call lookup query:{argument} # query:other"
    raw, call = _dispatches(tmp_path, command)
    assert raw["request_body"] == {"command": command}
    assert call["request_body"] == {"query": value}


def test_comment_does_not_hide_a_failed_call(tmp_path):
    command = "set -e\nmcporter call lookup query:x # don't use --help"
    details = {"status": "completed", "exitCode": 1}
    raw, call = _dispatches(tmp_path, command, details=details)
    assert raw["mcporter_transport_for"] == call["tool_use_id"]
    assert call["response_status"] == 500


def test_comment_ends_at_newline_before_another_command(tmp_path):
    command = "mcporter call lookup query:x # --help\nfalse"
    details = {"status": "completed", "exitCode": 1}
    _, call = _dispatches(tmp_path, command, details=details)
    assert call["request_body"] == {"query": "x"}
    assert call["response_status"] == 200


def test_single_quoted_continuation_is_data(tmp_path):
    value = "a\\\nb"
    _, call = _dispatches(tmp_path, f"mcporter call lookup query:'{value}'")
    assert call["request_body"] == {"query": value}


def test_escaped_backslash_does_not_join_commands(tmp_path):
    details = {"status": "completed", "exitCode": 1}
    command = "mcporter call lookup query:x\\\\\nfalse"
    _, call = _dispatches(tmp_path, command, details=details)
    assert call["request_body"] == {"query": "x\\"}
    assert call["response_status"] == 200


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


@pytest.mark.parametrize(
    "output, expected",
    [
        ('{"status_code":404,"content":"not found"}', 200),
        ('{"status_code":200,"content":"article"}', 200),
        ('{"detail":[{"type":"missing","loc":["body"],"msg":"required"}]}', 422),
    ],
)
def test_foreground_warning_keeps_tool_output(tmp_path, output, expected):
    display = "Warning: background execution is disabled\n\n" + output
    details = {"status": "completed", "exitCode": 0, "aggregated": output}
    raw, tool = _dispatches(
        tmp_path, "mcporter call lookup", details=details, text=display
    )
    assert raw["response_body"] == display
    assert raw["response_status"] == 200
    assert tool["response_body"] == output
    assert tool["response_status"] == expected


@pytest.mark.parametrize(
    "output, display, expected",
    [
        ("ok", "Error: no reply", 500),
        ("Error: no reply", "truncated", 500),
        ("   ", "original", 200),
        (None, "original", 200),
        ({"unexpected": True}, "original", 200),
    ],
)
def test_foreground_error_and_fallback(tmp_path, output, display, expected):
    details = {"status": "completed", "exitCode": 0, "aggregated": output}
    raw, tool = _dispatches(
        tmp_path, "mcporter call lookup", details=details, text=display
    )
    assert raw["response_body"] == display
    assert tool["response_status"] == expected
    if expected == 200:
        assert tool["response_body"] == display


def test_compound_exec_keeps_display_text(tmp_path):
    details = {"status": "completed", "exitCode": 0, "aggregated": "other output"}
    _, tool = _dispatches(
        tmp_path, "mcporter call lookup && echo done", details=details
    )
    assert tool["response_body"] == "found"


@pytest.mark.parametrize(
    "command, details",
    [
        ("mcporter call lookup", None),
        ("mcporter call lookup | cat", {"status": "completed", "exitCode": 0}),
    ],
)
@pytest.mark.parametrize(
    "output, expected",
    [
        ('{\n  "clawEvalStatus": 404\n}', 404),
        ('{"clawEvalStatus":503}', 503),
        ('{"clawEvalStatus":200}', 200),
        ('{"clawEvalStatus":"404"}', 200),
        ('{"clawEvalStatus":404,"record":"ok"}', 200),
        ('{"clawEvalStatus":200,"clawEvalStatus":404}', 200),
        ('{"data":{"clawEvalStatus":404}}', 200),
        ('{"clawEvalStatus":404}\n{}', 200),
    ],
)
def test_bridge_status_without_a_tool_exit(
    tmp_path: Path, command: str, details: dict | None, output: str, expected: int
) -> None:
    raw, tool = _dispatches(tmp_path, command, details=details, text=output)
    assert raw["response_body"] == tool["response_body"] == output
    assert raw["response_status"] == 200
    assert tool["response_status"] == expected


_RAW_FAILURE = (
    "{\n  content: [\n    {\n      type: 'text',\n"
    """      text: '{\\n' +\n        '  "error": "unavailable"\\n' +\n        '}'\n"""
    "    }\n  ],\n  structuredContent: { clawEvalStatus: 503 },\n"
    "  isError: true\n}\n"
)
_WARNING = "(node:123) ExperimentalWarning: SQLite is experimental\n"


@pytest.mark.parametrize(
    "output, expected",
    [
        (_RAW_FAILURE, 503),
        (_WARNING + _RAW_FAILURE + _WARNING, 503),
        (_RAW_FAILURE.replace("503", "429").replace("\n", "\r\n"), 429),
        (_WARNING + '{"clawEvalStatus":404}\n', 404),
        (_RAW_FAILURE.replace("true", "false"), 200),
        (_RAW_FAILURE.replace("503", "200"), 200),
        (_RAW_FAILURE.replace("503", "'503'"), 200),
        (_RAW_FAILURE.replace("503", "200, clawEvalStatus: 503"), 200),
        (_RAW_FAILURE.replace("text: ", "text: other + "), 200),
        (_RAW_FAILURE.replace("}\n  ]", "}, { type: 'text', text: 'ok' }\n  ]"), 200),
        (_RAW_FAILURE + _RAW_FAILURE, 200),
        (_RAW_FAILURE + "unrelated", 200),
        ('{"clawEvalStatus":\n' + _WARNING + "503}", 200),
        ('{"error":"internal_server_error"}', 200),
    ],
)
def test_piped_bridge_failure_requires_one_complete_receipt(
    tmp_path: Path, output: str, expected: int
) -> None:
    raw, tool = _dispatches(
        tmp_path,
        "mcporter call lookup | cat",
        details={"status": "completed", "exitCode": 0},
        text=output,
    )
    assert raw["response_body"] == tool["response_body"] == output
    assert raw["response_status"] == 200
    assert tool["response_status"] == expected


def test_raw_receipt_does_not_replace_a_failed_exec(tmp_path: Path) -> None:
    _, tool = _dispatches(
        tmp_path,
        "mcporter call lookup --output raw",
        details={"status": "failed", "exitCode": 1},
        text=_RAW_FAILURE,
    )
    assert tool["response_status"] == 500


def test_template_literal_raw_receipt_uses_bridge_status(tmp_path: Path) -> None:
    text = '{"error": "Call failed: can\'t reach upstream"}'
    raw = (
        "{\n  content: [\n    {\n      type: 'text',\n"
        f"      text: `{text}`\n"
        "    }\n  ],\n  structuredContent: { clawEvalStatus: 503 },\n"
        "  isError: true\n}\n"
    )
    raw_dispatch, tool = _dispatches(
        tmp_path,
        "mcporter call lookup | cat",
        details={"status": "completed", "exitCode": 0},
        text=raw,
    )
    assert raw_dispatch["response_status"] == 200
    assert raw_dispatch["response_body"] == raw
    assert tool["response_status"] == 503


def test_generic_node_warning_receipt_uses_bridge_status(tmp_path: Path) -> None:
    warning = (
        "(node:77) Warning: legacy api\n"
        "(Use `node --trace-warnings ...` to show where the warning was created)\n"
    )
    output = warning + '{"clawEvalStatus": 404}\n'
    raw_dispatch, tool = _dispatches(
        tmp_path,
        "mcporter call lookup | cat",
        details={"status": "completed", "exitCode": 0},
        text=output,
    )
    assert raw_dispatch["response_status"] == 200
    assert tool["response_status"] == 404


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("claw-eval-demo.lookup outlook", {"query": "outlook"}),
        ("claw-eval-demo lookup --output json 'new mail'", {"query": "new mail"}),
        (
            "--server claw-eval-demo --tool lookup -- https://a.test/?q=x",
            {"query": "https://a.test/?q=x"},
        ),
        (
            "claw-eval-demo.lookup --query fixed second",
            {"query": "fixed", "folder": "second"},
        ),
        (
            "claw-eval-demo.lookup first folder:sent",
            {"query": "first", "folder": "sent"},
        ),
        (
            "claw-eval-demo.lookup -- help query:literal",
            {"query": "help", "folder": "query:literal"},
        ),
        ("claw-eval-demo.lookup query:fixed extra fields", {"query": "fixed"}),
        ("--server claw-eval-demo lookup --timeout 3", {}),
    ],
)
def test_mcporter_positional_requests(
    tmp_path: Path, args: str, expected: dict[str, str]
) -> None:
    command = f"mcporter call {args}"
    fields = {"query": {"type": "string"}, "folder": {"type": "string"}}
    raw, virtual = _dispatches(tmp_path, command, fields=fields)
    assert raw["request_body"] == {"command": command}
    assert virtual["request_body"] == expected


@pytest.mark.parametrize(
    ("args", "query"),
    [
        ("outlook 2>/dev/null", "outlook"),
        ("outlook 2>>errors.log", "outlook"),
        ("-- https://a.test/?q=x 2>&1", "https://a.test/?q=x"),
        ("2>'error log' outlook", "outlook"),
        ("outlook 2>errors | cat", "outlook"),
        ("outlook 2\\\n>/dev/null", "outlook"),
        ("2 >/dev/null", "2"),
        ("'2'>/dev/null", "2"),
        (r"\2>/dev/null", "2"),
        ("'2>/dev/null'", "2>/dev/null"),
        ("version2>/dev/null", "version2"),
        ("'message 2'>/dev/null", "message 2"),
        (r"message\ 2>/dev/null", "message 2"),
    ],
)
def test_mcporter_redirects_keep_positional_input(
    tmp_path: Path, args: str, query: str
) -> None:
    command = f"mcporter call claw-eval-demo.lookup {args}"
    raw, virtual = _dispatches(tmp_path, command, fields={"query": {"type": "string"}})
    assert raw["request_body"] == {"command": command}
    assert virtual["request_body"] == {"query": query}


def _dispatches(
    tmp_path: Path, command: str, *, details=None, text="found", fields=None
) -> list[dict]:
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
                "content": [{"type": "text", "text": text}],
            },
        },
    ]
    session.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8"
    )
    output = tmp_path / "trace.jsonl"
    task = {
        "task_id": "T001",
        "tools": [
            {
                "name": "lookup",
                "input_schema": {
                    "type": "object",
                    "properties": fields
                    or {
                        "recipients": {"type": "array", "items": {"type": "string"}},
                        "title": {"type": "string"},
                        "ids": {"type": "array"},
                        "numbers": {"type": "array", "items": {"type": "integer"}},
                    },
                },
            }
        ],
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
