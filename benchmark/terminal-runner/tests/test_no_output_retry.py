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

"""Verify the no-output retry with a local subprocess and a Harbor stub.

No model service or Docker is involved.
"""

import asyncio
import json
import os
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.parametrize("stderr", ["", "booting"])
def test_no_output_guard_returns_its_reason_and_preserves_stderr(runner: Any, stderr: str) -> None:
    code = f"import sys,time; sys.stderr.write({stderr!r}); sys.stderr.flush(); time.sleep(3)"
    returncode, stdout, error = runner.OpenClawExternalAgent._sync_run_openclaw(
        [sys.executable, "-c", code]
    )
    assert returncode != 0
    assert stdout == ""
    assert "no stdout for" in error and "likely API hang" in error
    assert error.startswith(stderr)


def _reply(text: str) -> tuple[int, str, str]:
    return (
        0,
        json.dumps(
            {
                "meta": {"agentMeta": {"sessionId": "fixture-session"}},
                "payloads": [{"text": text}],
            }
        ),
        "",
    )


def _run_loop(
    runner: Any,
    replies: list[tuple[int, str, str]],
    session_files: dict[str, int] | None = None,
) -> tuple[dict[str, Any], list[list[str]]]:
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "fixture"
    agent._harbor_container_id = "fixture-container"
    commands = []

    def run(
        cmd: list[str], extra_env: Any = None, cancelled: Any = None
    ) -> tuple[int, str, str]:
        if not commands and session_files:
            profile = cmd[cmd.index("--profile") + 1]
            sessions = (
                Path.home() / f".openclaw-{profile}" / "agents" / "main" / "sessions"
            )
            sessions.mkdir(parents=True)
            for mtime, (name, tokens) in enumerate(session_files.items(), start=1):
                path = sessions / name
                usage = {"input": tokens - 1, "output": 1, "totalTokens": tokens}
                event = {"type": "message", "message": {"usage": usage}}
                path.write_text(json.dumps(event) + "\n", encoding="utf-8")
                os.utime(path, (mtime, mtime))
        commands.append(list(cmd))
        assert replies, "unexpected extra OpenClaw invocation"
        return replies.pop(0)

    async def execute(environment: Any, command: str) -> Any:
        return types.SimpleNamespace(exit_code=0, stdout="done", stderr="")

    agent._sync_run_openclaw = run
    agent._env_exec = execute
    result = asyncio.run(agent._run_agent_loop("fixture task", object()))
    return result, commands


def test_later_completion_does_not_spend_an_extra_turn(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "2")
    result, calls = _run_loop(
        runner,
        [
            _reply("```bash\nprintf ok\n```"),
            _reply("I could not report TASK_COMPLETE earlier. Tests passed. TASK_COMPLETE"),
        ],
    )
    assert result["returncode"] == 0, result["stderr"]
    assert len(calls) == 2
    assert [e["command"] for e in result["harbor_executions"]] == ["printf ok"]


def test_mirrored_exec_is_relayed_once_per_call_id(runner: Any) -> None:
    command = "printf x >> result"
    call = {"name": "exec", "arguments": {"command": command}}
    first = dict(call, id="call-1", type="toolCall")
    reply = {
        "payloads": [{"content": [first]}],
        "meta": {"tool_calls": [
            {"id": "call-1", "function": call},
            {"id": "call-2", "function": call},
        ]},
    }
    result, _ = _run_loop(
        runner, [(0, json.dumps(reply), ""), _reply("TASK_COMPLETE")],
    )
    assert [item["command"] for item in result["harbor_executions"]] == [command, command]


def test_missing_or_unusable_call_ids_do_not_suppress_exec(runner: Any) -> None:
    call = {"name": "exec", "arguments": {"command": "date"}}
    calls = [call, call, dict(call, id=[]), dict(call, id=" ")]
    extract = runner.OpenClawExternalAgent._extract_toolcall_commands
    assert extract({"meta": {"toolCalls": calls}}) == ["date"] * 4


@pytest.mark.skipif(os.name != "posix", reason="requires inherited POSIX pipes")
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_capped_reply_cannot_finish_trial_after_wrapper_exit(
    runner: Any, monkeypatch: pytest.MonkeyPatch, stream: str,
) -> None:
    monkeypatch.setenv("OPENCLAW_MAX_STDOUT_BYTES", "1024")
    monkeypatch.setenv("OPENCLAW_MAX_STDERR_BYTES", "1024")
    # The wrapper reports success, but its child still owns both pipes.
    code = f"""
import os, time
os.write(1, {_reply("TASK_COMPLETE")[1].encode()!r})
if os.fork() == 0:
    time.sleep(0.2)
    os.write({1 if stream == "stdout" else 2}, b"x" * 2048)
    os._exit(0)
os._exit(0)
"""
    capped = runner.OpenClawExternalAgent._sync_run_openclaw([sys.executable, "-c", code])
    result, commands = _run_loop(
        runner, [_reply("```bash\nprintf done\n```"), capped],
    )
    assert result["returncode"] != 0
    assert len(commands) == 2
    assert len(result["harbor_executions"]) == 1
    assert f"{stream} exceeded 1024" in result["stderr"]
    assert "TASK_COMPLETE" in result["stdout"]


@pytest.mark.skipif(os.name != "posix", reason="requires inherited POSIX pipes")
def test_total_timeout_does_not_relay_a_command_from_an_exited_wrapper(
    runner: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner.OpenClawExternalAgent, "_OPENCLAW_TIMEOUT_SEC", 1)
    monkeypatch.setenv("OPENCLAW_TIMEOUT", "1")
    monkeypatch.setenv("OPENCLAW_NO_OUTPUT_TIMEOUT", "10")
    reply = _reply("```bash\nprintf stale\n```")[1].encode()
    code = f"""
import os, time
if os.fork() == 0:
    time.sleep(30)
    os._exit(0)
os.write(1, {reply!r})
os._exit(0)
"""
    expired = runner.OpenClawExternalAgent._sync_run_openclaw([sys.executable, "-c", code])
    result, calls = _run_loop(runner, [expired, _reply("TASK_COMPLETE")])
    assert result["harbor_executions"] == []
    assert len(calls) == 1
    assert result["returncode"] != 0
    assert "total timeout after 1s" in result["stderr"]
    assert result["stdout"] == reply.decode()


def test_successful_retry_establishes_the_session_for_the_next_turn(runner: Any) -> None:
    failure = (-9, "", "no stdout for 1s (likely API hang)")
    result, commands = _run_loop(
        runner,
        [
            failure,
            _reply("```bash\nprintf done\n```"),
            _reply("TASK_COMPLETE"),
        ],
    )
    assert result["returncode"] == 0
    assert len(commands) == 3
    assert commands[0] == commands[1]
    assert commands[2][commands[2].index("--session-id") + 1] == "fixture-session"
    assert len(result["harbor_executions"]) == 1


def test_real_no_output_failure_reaches_the_existing_retry_policy(runner: Any) -> None:
    failure = runner.OpenClawExternalAgent._sync_run_openclaw(
        [sys.executable, "-c", "import time; time.sleep(3)"]
    )
    result, commands = _run_loop(
        runner, [failure, _reply("```bash\nprintf done\n```"), _reply("TASK_COMPLETE")]
    )
    assert result["returncode"] == 0
    assert len(commands) == 3
    assert commands[2][commands[2].index("--session-id") + 1] == "fixture-session"


def test_initial_success_preserves_the_session(runner: Any) -> None:
    result, commands = _run_loop(
        runner,
        [
            _reply("```bash\nprintf done\n```"),
            _reply("TASK_COMPLETE"),
        ],
    )
    assert result["returncode"] == 0
    assert len(commands) == 2
    assert result["openclaw_profile_dir"] == str(Path.home() / ".openclaw-fixture")
    assert commands[1][commands[1].index("--session-id") + 1] == "fixture-session"


@pytest.mark.parametrize("kind", ["directory", "file"])
def test_occupied_profile_survives_a_new_trial(
    runner: Any, tmp_path: Path, kind: str
) -> None:
    occupied = tmp_path / ".openclaw-fixture"
    if kind == "directory":
        occupied.mkdir()
    original = occupied / "openclaw.json" if kind == "directory" else occupied
    original.write_bytes(b'{"keep":true}\n')

    failure = (-9, "", "no stdout for 1s (likely API hang)")
    result, commands = _run_loop(
        runner,
        [failure, _reply("```bash\nprintf done\n```"), _reply("TASK_COMPLETE")],
        session_files={"fixture-session.jsonl": 6},
    )

    assert original.read_bytes() == b'{"keep":true}\n'
    assert result["returncode"] == 0
    assert len(commands) == 3
    profile = Path(result["openclaw_profile_dir"])
    assert profile != occupied and profile.parent == tmp_path
    assert (profile / "openclaw.json").is_file()
    for cmd in commands:
        assert profile.name == ".openclaw-" + cmd[cmd.index("--profile") + 1]
    assert result["session_tokens"]["total_tokens"] == 6


def test_repeated_hangs_stop_after_exactly_one_retry(runner: Any) -> None:
    failure = (-9, "", "no stdout for 1s (likely API hang)")
    result, commands = _run_loop(runner, [failure, failure])
    assert result["returncode"] == -9
    assert len(commands) == 2


@pytest.mark.parametrize(
    ("output", "diagnostic"),
    [
        ("", ""),
        ('{"payloads": []}', ""),
        ('[{"payloads":[{"text":"TASK_COMPLETE"}]}]', ""),
        ('{"payloads": [null, {}]}', ""),
        ('{"payloads": [{"text": "  "}, {"text": null}]}', ""),
        ('{"payloads": [{"content": []}]}', ""),
        ('{"meta":{"finalAssistantVisibleText":null,"toolCalls":[]}}', ""),
        ('{"meta":{"toolCalls":[{"id":"c1"}]}}', ""),
        ('{"meta":{"tool_calls":[{"function":{"name":" "}}]}}', ""),
        ('{"payloads": [', "truncated"),
        ("", '{"level":"warn","meta":{"source":"cli"}}'),
    ],
)
def test_missing_cli_reply_stops_without_reprompt(
    runner: Any, monkeypatch: pytest.MonkeyPatch, output: str, diagnostic: str
) -> None:
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "0")
    result, calls = _run_loop(runner, [
        (0, output, diagnostic),
        _reply("```bash\nprintf unexpected\n```"),
        _reply("TASK_COMPLETE"),
    ])
    assert len(calls) == 1
    assert result["returncode"] != 0
    assert result["stdout"] == output
    assert result["stderr"].startswith(diagnostic)
    assert "missing OpenClaw JSON reply" in result["stderr"]
    assert result["harbor_executions"] == []


@pytest.mark.parametrize("envelope", [{}, {"payloads": []}])
@pytest.mark.parametrize("reason", ["error", "length"])
def test_empty_payloads_preserve_explicit_failure(
    runner: Any, envelope: dict[str, Any], reason: str
) -> None:
    failure = {**envelope, "meta": {"stopReason": reason}}
    _, stale, _ = _reply("```bash\nprintf stale\n```")
    result, calls = _run_loop(runner, [(0, json.dumps(failure), stale)])
    assert len(calls) == 1
    assert result["returncode"] != 0
    assert result["parsed_json"] == failure


@pytest.mark.parametrize(
    "envelope",
    [
        {"payloads": [{"text": "  "}]},
        {"payloads": [{"content": []}]},
        {"payloads": [{"content": [{"type": "text", "text": " "}]}]},
        {"payloads": [{"content": [{"type": "toolCall"}]}]},
        {"payloads": [{"content": [{"type": "thinking", "text": "still working"}]}]},
        {"payloads": [{"content": [{"type": "toolResult", "text": "done"}]}]},
        {
            "payloads": [{"isError": True, "text": "retry failed"}],
            "meta": {"finalAssistantVisibleText": "retry failed"},
        },
        {"meta": {"toolCalls": [{"id": "c1", "name": None}]}},
        {"meta": {"tool_calls": [{"id": "c1", "function": {}}]}},
    ],
)
def test_unusable_envelope_does_not_hide_stderr_abort(
    runner: Any, envelope: dict[str, Any]
) -> None:
    abort = {"meta": {"aborted": True}}
    result, calls = _run_loop(
        runner,
        [
            _reply("```bash\nprintf ok\n```"),
            (0, json.dumps(envelope), json.dumps(abort)),
            _reply("TASK_COMPLETE"),
        ],
    )
    assert len(calls) == 2
    assert result["returncode"] != 0
    assert result["parsed_json"] == abort
    assert [item["command"] for item in result["harbor_executions"]] == ["printf ok"]


@pytest.mark.parametrize(
    "call",
    [
        {"type": "toolCall", "name": "exec", "arguments": {"command": "printf ok"}},
        {
            "type": "function",
            "function": {"name": "exec", "arguments": '{"command":"printf ok"}'},
        },
    ],
)
def test_blank_text_keeps_payload_tool_call(runner: Any, call: dict[str, Any]) -> None:
    output = json.dumps({"payloads": [{"text": " ", "content": [call]}]})
    result, _ = _run_loop(runner, [(0, output, ""), _reply("TASK_COMPLETE")])
    assert result["returncode"] == 0
    assert [item["command"] for item in result["harbor_executions"]] == ["printf ok"]


@pytest.mark.parametrize("layout", ["payloads", "toolCalls", "tool_calls"])
def test_blank_outer_name_keeps_the_nested_function(runner: Any, layout: str) -> None:
    call = {
        "type": "function",
        "name": " \t",
        "arguments": {"command": "printf placeholder"},
        "function": {"name": "exec", "arguments": '{"command":"printf nested"}'},
    }
    if layout == "payloads":
        reply = {"payloads": [{"content": [call]}]}
    else:
        reply = {"meta": {layout: [call]}}
    result, _ = _run_loop(runner, [(0, json.dumps(reply), ""), _reply("TASK_COMPLETE")])
    assert result["returncode"] == 0
    assert [item["command"] for item in result["harbor_executions"]] == ["printf nested"]


def test_nonblank_outer_name_keeps_precedence(runner: Any) -> None:
    call = {"name": "read", "function": {"name": "exec", "arguments": {"command": "printf nested"}}}
    reply = {"meta": {"tool_calls": [call]}}
    assert runner.OpenClawExternalAgent._extract_toolcall_commands(reply) == []


@pytest.mark.parametrize("call", [{"name": "read"}, {"function": {"name": "read"}}])
def test_named_tool_metadata_counts_without_text(
    runner: Any, call: dict[str, Any]
) -> None:
    reply = {"meta": {"tool_calls": [None, {"id": "c1"}, call]}}
    parse = runner.OpenClawExternalAgent._parse_openclaw_response
    assert parse(json.dumps(reply), '{"meta":{"aborted":true}}') == reply


@pytest.mark.parametrize(
    "output",
    [
        '{"payloads":[]}',
        '{"payloads":[{"text":" "}]}',
        '{"meta":{"toolCalls":[{"name":" "}]}}',
        '{"meta":{"tool_calls":[{"function":null}]}}',
    ],
)
def test_empty_envelope_does_not_shadow_stderr_reply(runner: Any, output: str) -> None:
    _, reply, _ = _reply("```bash\nprintf ok\n```")
    result, calls = _run_loop(runner, [
        (0, output, reply),
        _reply("TASK_COMPLETE"),
    ])
    assert len(calls) == 2
    assert result["returncode"] == 0


def test_missing_cli_reply_on_retry_stops_after_second_call(runner: Any) -> None:
    result, calls = _run_loop(runner, [
        (-9, "", "no stdout for 1s (likely API hang)"),
        (0, "", "no response"),
        _reply("unexpected"),
    ])
    assert len(calls) == 2
    assert result["returncode"] != 0
    assert "missing OpenClaw JSON reply" in result["stderr"]


def test_ordinary_failure_is_not_retried(runner: Any) -> None:
    result, commands = _run_loop(runner, [(2, "", "ordinary failure")])
    assert result["returncode"] == 2
    assert len(commands) == 1


@pytest.mark.parametrize(
    ("session_id", "expected_file", "expected_tokens"),
    [
        ("fixture-session", "fixture-session.jsonl", 6),
        ("missing-session", None, None),
        (" \t ", "fixture-session-extra.jsonl", 91),
        (" fixture-session ", "fixture-session.jsonl", 6),
        (None, "fixture-session-extra.jsonl", 91),
    ],
)
def test_completed_trial_attributes_tokens_to_its_session(
    runner: Any,
    session_id: str | None,
    expected_file: str | None,
    expected_tokens: int | None,
) -> None:
    def reply(text: str) -> tuple[int, str, str]:
        response = {
            "meta": {"agentMeta": {"sessionId": session_id}},
            "payloads": [{"text": text}],
        }
        return 0, json.dumps(response), ""

    result, commands = _run_loop(
        runner,
        [reply("```bash\nprintf done\n```"), reply("TASK_COMPLETE")],
        session_files={"fixture-session.jsonl": 6, "fixture-session-extra.jsonl": 91},
    )

    assert result["returncode"] == 0
    assert len(commands) == 2
    if session_id and session_id.strip():
        assert commands[1][commands[1].index("--session-id") + 1] == session_id.strip()
    else:
        assert "--session-id" not in commands[1]
    context = types.SimpleNamespace()
    runner.OpenClawExternalAgent()._populate_context(context, result)
    assert context.metadata["openclaw"]["session_id"] == ((session_id or "").strip() or None)
    if expected_file is None:
        assert "session_tokens" not in result
    else:
        assert result["session_tokens"]["session_file"] == expected_file
        assert result["session_tokens"]["total_tokens"] == expected_tokens


@pytest.mark.parametrize("session_id", ["fixture-session", None])
def test_session_tokens_stay_in_the_literal_trial_directory(
    runner: Any, tmp_path: Path, session_id: str | None
) -> None:
    # A glob over run[1] would read the same filename from run1 instead.
    for home, tokens in (("run1", 91), ("run[1]", 6)):
        sessions = tmp_path / home / "profile" / "agents" / "main" / "sessions"
        sessions.mkdir(parents=True)
        usage = {"input": tokens - 1, "output": 1, "totalTokens": tokens}
        event = {"type": "message", "message": {"usage": usage}}
        (sessions / "fixture-session.jsonl").write_text(
            json.dumps(event) + "\n", encoding="utf-8"
        )

    profile = tmp_path / "run[1]" / "profile"
    agent = runner.OpenClawExternalAgent()
    report = agent._collect_session_tokens(str(profile), "main", session_id)
    assert report is not None
    assert report["total_tokens"] == 6


@pytest.mark.parametrize("last_text", ["Still working", "```bash\nprintf last\n```"])
def test_iteration_budget_preserves_last_turn(
    runner: Any, monkeypatch: pytest.MonkeyPatch, last_text: str
) -> None:
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "2")
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "budget"
    reply = {
        "meta": {"agentMeta": {"sessionId": "fixture-session", "model": "fixture-model"}},
        "payloads": [{"text": last_text}],
    }
    stdout = json.dumps(reply)
    invoke = AsyncMock(side_effect=[
        _reply("First turn"),
        (0, stdout, "last diagnostic"),
    ])
    monkeypatch.setattr(agent, "_run_openclaw", invoke)
    execute = AsyncMock(return_value=types.SimpleNamespace(return_code=0))
    context = types.SimpleNamespace()

    with pytest.raises(RuntimeError, match="Max iterations reached"):
        asyncio.run(agent.run("task", types.SimpleNamespace(exec=execute), context))

    assert invoke.await_count == 2
    metadata = context.metadata
    assert metadata["exit_code"] == 1
    assert metadata["iterations"] == 2
    assert metadata["stdout"] == stdout
    assert metadata["stderr"] == "last diagnostic\nMax iterations reached"
    assert metadata["openclaw"]["session_id"] == "fixture-session"
    assert metadata["openclaw"]["model"] == "fixture-model"
    assert metadata["final_message"] == last_text
    if "printf last" in last_text:
        execute.assert_awaited_once_with("printf last")
        assert metadata["harbor_executions"][0]["command"] == "printf last"
    else:
        execute.assert_not_awaited()


def test_failed_trial_uses_the_session_in_its_response(runner: Any) -> None:
    _, response, _ = _reply("trial failed")
    result, commands = _run_loop(
        runner,
        [(2, response, "ordinary failure")],
        session_files={"fixture-session.jsonl": 6, "fixture-session-extra.jsonl": 91},
    )

    assert result["returncode"] == 2
    assert len(commands) == 1
    assert result["session_tokens"]["session_file"] == "fixture-session.jsonl"
    assert result["session_tokens"]["total_tokens"] == 6


@pytest.mark.parametrize(
    ("failure", "text"),
    [
        ({"aborted": True, "livenessState": "blocked"}, "Request timed out"),
        ({"stopReason": "error"}, "TASK_COMPLETE"),
        ({"stopReason": "aborted"}, "```bash\nprintf stale\n```"),
        ({"stopReason": "length"}, "TASK_COMPLETE:"),
        ({"stopReason": "length"}, "```bash\nprintf partial\n```\nNext run"),
        ({"error": {"kind": "context_overflow"}}, "Context exceeded"),
    ],
)
def test_failed_turn_stops_before_routing(
    runner: Any, failure: dict[str, Any], text: str
) -> None:
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "fixture"
    meta = {**failure, "agentMeta": {"sessionId": "fixture-session"}}
    reply = json.dumps({"meta": meta, "payloads": [{"text": text}]})
    agent._sync_run_openclaw = Mock(
        side_effect=[
            _reply("```bash\nprintf first\n```"),
            (0, reply, "provider diagnostic"),
            _reply("TASK_COMPLETE"),
        ]
    )
    execute = AsyncMock(return_value=types.SimpleNamespace(return_code=0))
    context = types.SimpleNamespace()
    with pytest.raises(RuntimeError, match="OpenClaw execution failed"):
        asyncio.run(
            agent.run("fixture task", types.SimpleNamespace(exec=execute), context)
        )

    execute.assert_awaited_once_with("printf first")
    assert agent._sync_run_openclaw.call_count == 2
    assert context.metadata["exit_code"] != 0
    assert context.metadata["iterations"] == 2
    assert context.metadata["stdout"] == reply
    assert context.metadata["stderr"] == "provider diagnostic"
    assert context.metadata["openclaw"]["session_id"] == "fixture-session"
    assert context.metadata["openclaw"]["stop_reason"] == failure.get("stopReason")
    assert context.metadata["harbor_executions"][0]["command"] == "printf first"


def test_failed_turn_on_no_output_retry_keeps_session(runner: Any) -> None:
    _, text, _ = _reply("```bash\nprintf stale\n```")
    reply = json.loads(text)
    reply["meta"]["aborted"] = True
    result, commands = _run_loop(
        runner,
        [
            (-9, "", "no stdout for 1s (likely API hang)"),
            (0, "", json.dumps(reply)),
            _reply("TASK_COMPLETE"),
        ],
        session_files={"fixture-session.jsonl": 6, "unrelated.jsonl": 91},
    )
    assert len(commands) == 2
    assert result["returncode"] != 0
    assert result["parsed_json"] == reply
    assert result["harbor_executions"] == []
    assert result["session_tokens"]["total_tokens"] == 6


def test_explicit_error_takes_precedence_over_hang_diagnostic(runner: Any) -> None:
    reply = {"meta": {"stopReason": "error"}}
    failure = (7, json.dumps(reply), "no stdout for 1s (likely API hang)")
    result, commands = _run_loop(runner, [failure])
    assert len(commands) == 1
    assert result["returncode"] == 7
    assert result["parsed_json"] == reply


@pytest.mark.parametrize(
    "fields",
    [
        '"meta":{"aborted":true,"aborted":false}',
        r'"meta":{"stopReason":"length","stopReas\u006fn":"stop"}',
        '"meta":{"error":{"kind":"timeout","kind":""}}',
        '"meta":{"error":{"kind":"timeout"},"error":null}',
        '"meta":{"stopReason":"error"},"meta":{"stopReason":"stop"}',
    ],
)
@pytest.mark.parametrize("text", ["TASK_COMPLETE", "```sh\nprintf stale\n```"])
def test_later_duplicate_cannot_erase_a_failed_turn(
    runner: Any, fields: str, text: str
) -> None:
    reply = "{" + fields + ',"payloads":' + json.dumps([{"text": text}]) + "}"
    result, commands = _run_loop(
        runner,
        [
            _reply("```sh\nprintf first\n```"),
            (0, reply, ""),
            _reply("TASK_COMPLETE"),
        ],
    )
    assert result["returncode"] != 0
    assert len(commands) == 2
    assert result["stdout"] == reply
    assert [r["command"] for r in result["harbor_executions"]] == ["printf first"]
    if "stopReason" in fields:
        context = types.SimpleNamespace()
        runner.OpenClawExternalAgent()._populate_context(context, result)
        assert context.metadata["openclaw"]["stop_reason"] in ("length", "error")


@pytest.mark.parametrize(
    "flags",
    ['"isError":true,"isError":false', '"isError":false,"isError":true'],
)
def test_repeated_payload_error_cannot_hide_stderr_abort(
    runner: Any, flags: str
) -> None:
    warning = '{"payloads":[{' + flags + ',"text":"TASK_COMPLETE"}]}'
    abort = {"meta": {"aborted": True}}
    result, calls = _run_loop(
        runner,
        [
            _reply("```sh\nprintf first\n```"),
            (0, warning, json.dumps(abort)),
        ],
    )
    assert len(calls) == 2
    assert result["returncode"] != 0
    assert result["parsed_json"] == abort
    assert result["stdout"] == warning
    assert [row["command"] for row in result["harbor_executions"]] == ["printf first"]


def test_repeated_payload_error_keeps_valid_sibling(runner: Any) -> None:
    reply = (
        '{"payloads":['
        '{"isError":true,"isError":false,"text":"```sh\\nprintf stale\\n```"},'
        '{"isError":false,"isError":false,"text":"```sh\\nprintf ok\\n```"}]}'
    )
    result, _ = _run_loop(runner, [(0, reply, ""), _reply("TASK_COMPLETE")])
    assert result["returncode"] == 0
    assert [row["command"] for row in result["harbor_executions"]] == ["printf ok"]


def test_nonfailure_duplicates_and_tool_metadata_leave_reply_usable(
    runner: Any,
) -> None:
    reply = (
        '{"meta":{"aborted":false,"aborted":false,"stopReason":"stop",'
        '"log":{"stopReason":"error","stopReason":"stop"}},'
        '"payloads":[{"text":"TASK_COMPLETE"}]}'
    )
    result, _ = _run_loop(runner, [_reply("```sh\nprintf first\n```"), (0, "", reply)])
    assert result["returncode"] == 0
    assert result["parsed_json"] == json.loads(reply)


@pytest.mark.parametrize("reply_on_stderr", [False, True])
def test_quoted_hang_reason_does_not_discard_valid_turn(
    runner: Any, reply_on_stderr: bool
) -> None:
    reason = "OpenClaw: no stdout for 1s (likely API hang)"
    _, reply, _ = _reply(f"Previous diagnostic: {reason}\n```bash\nprintf ok\n```")
    turn = (0, "", reply) if reply_on_stderr else (0, reply, reason)
    result, commands = _run_loop(runner, [turn, _reply("TASK_COMPLETE")])
    assert result["returncode"] == 0
    assert [item["command"] for item in result["harbor_executions"]] == ["printf ok"]
    assert len(commands) == 2
    assert "--session-id" in commands[1]


def test_quoted_hang_reason_on_retry_keeps_stderr_reply(runner: Any) -> None:
    reason = "OpenClaw: no stdout for 1s (likely API hang)"
    _, reply, _ = _reply(f"Previous diagnostic: {reason}\n```bash\nprintf ok\n```")
    result, commands = _run_loop(
        runner, [(-9, "", reason), (0, "", reply), _reply("TASK_COMPLETE")],
    )
    assert result["returncode"] == 0
    assert len(commands) == 3
    assert len(result["harbor_executions"]) == 1


def test_diagnostic_does_not_hide_a_later_reply_on_the_same_stream(runner: Any) -> None:
    warning = {"payloads": [{"isError": True, "text": "TASK_COMPLETE"}]}
    _, reply, _ = _reply("```bash\nprintf ok\n```")
    result, calls = _run_loop(
        runner,
        [(0, json.dumps(warning) + "\n" + reply, ""), _reply("TASK_COMPLETE")],
    )
    assert [row["command"] for row in result["harbor_executions"]] == ["printf ok"]
    assert calls[1][calls[1].index("--session-id") + 1] == "fixture-session"
    assert result["returncode"] == 0


@pytest.mark.parametrize("stderr", ["", '{"meta":{"agentMeta":{}}}'])
def test_commandless_warning_can_still_reprompt(runner: Any, stderr: str) -> None:
    warning = {
        "meta": {"aborted": False, "stopReason": "stop", "error": None},
        "payloads": [{"isError": True, "text": "A tool was unavailable"}],
    }
    result, commands = _run_loop(
        runner,
        [
            (0, json.dumps(warning), stderr),
            _reply("```bash\nprintf ok\n```"),
            _reply("TASK_COMPLETE"),
        ],
    )
    assert len(commands) == 3
    assert result["returncode"] == 0


@pytest.mark.parametrize("meta", [
    "unavailable",
    {"agentMeta": ["unexpected"]},
    {"systemPromptReport": 42},
])
def test_optional_metadata_does_not_hide_completion(runner: Any, meta: Any) -> None:
    reply = {"meta": meta, "payloads": [{"text": "TASK_COMPLETE"}]}
    result, commands = _run_loop(runner, [_reply("```bash\nprintf done\n```"), (0, json.dumps(reply), "")])
    context = types.SimpleNamespace()
    runner.OpenClawExternalAgent()._populate_context(context, result)

    assert len(commands) == 2
    assert context.metadata["final_message"] == "TASK_COMPLETE"
    assert context.metadata["openclaw"]["session_id"] is None


def test_invalid_payloads_keep_valid_metadata(runner: Any) -> None:
    reply = {
        "meta": {"agentMeta": {"sessionId": "abc"}, "finalAssistantVisibleText": "TASK_COMPLETE"},
        "payloads": 42,
    }
    result, _ = _run_loop(runner, [_reply("```bash\nprintf done\n```"), (0, json.dumps(reply), "")])
    context = types.SimpleNamespace()
    runner.OpenClawExternalAgent()._populate_context(context, result)
    assert context.metadata["openclaw"]["session_id"] == "abc"
    assert context.metadata["final_message"] == "TASK_COMPLETE"


@pytest.mark.parametrize(
    "mode",
    ["stderr_warning", "stdout_warning_stderr_reply", "same_stream_warning"],
)
def test_json_warning_does_not_hide_agent_reply(runner: Any, mode: str) -> None:
    warning = '{"level":"warn","message":"using cached settings"}'
    _, stdout_reply, _ = _reply("```bash\nprintf done\n```")
    if mode == "stderr_warning":
        first = (0, stdout_reply, warning)
    elif mode == "stdout_warning_stderr_reply":
        first = (0, warning, stdout_reply)
    else:
        first = (0, f"{warning}\n{stdout_reply}", "")

    result, commands = _run_loop(
        runner,
        [first, _reply("TASK_COMPLETE")],
    )

    assert result["returncode"] == 0
    assert len(result["harbor_executions"]) == 1
    assert len(commands) == 2
    assert commands[1][commands[1].index("--session-id") + 1] == "fixture-session"


@pytest.mark.parametrize("on_stderr", [True, False])
@pytest.mark.parametrize(
    "history",
    [{"payloads": [{"text": "TASK_COMPLETE"}]}, {"meta": {"aborted": True}}],
)
def test_array_history_cannot_end_the_current_turn(
    runner: Any, history: dict[str, Any], on_stderr: bool
) -> None:
    log = "[debug] " + json.dumps([history], indent=2)
    _, reply, _ = _reply("```bash\nprintf second\n```")
    turn = (0, log, reply) if on_stderr else (0, f"{log}\n[info] {reply}", "")
    result, calls = _run_loop(runner, [
        _reply("```bash\nprintf first\n```"),
        turn,
        _reply("TASK_COMPLETE"),
    ])
    assert result["returncode"] == 0
    assert len(calls) == 3
    assert [item["command"] for item in result["harbor_executions"]] == [
        "printf first", "printf second",
    ]


def test_json_warning_on_retry_still_recovers_reply_and_session(runner: Any) -> None:
    failure = (-9, "", "no stdout for 1s (likely API hang)")
    warning = '{"level":"warn","message":"using cached settings"}'
    _, stdout_reply, _ = _reply("```bash\nprintf done\n```")

    result, commands = _run_loop(
        runner,
        [failure, (0, stdout_reply, warning), _reply("TASK_COMPLETE")],
    )

    assert result["returncode"] == 0
    assert len(result["harbor_executions"]) == 1
    assert len(commands) == 3
    assert commands[2][commands[2].index("--session-id") + 1] == "fixture-session"


@pytest.mark.parametrize("value", ["9" * 5000, "[" * 1500 + "]" * 1500])
@pytest.mark.parametrize("same_stream", [True, False])
def test_unreadable_log_does_not_discard_valid_reply(runner: Any, value: str, same_stream: bool) -> None:
    _, reply, _ = _reply("```bash\nprintf ok\n```")
    log = '{"level":"warn","data":' + value + '}'
    turn = (0, log + "\n" + reply, "") if same_stream else (0, reply, log)
    result, calls = _run_loop(runner, [turn, _reply("TASK_COMPLETE")])
    assert result["returncode"] == 0
    assert len(calls) == 2
    assert [row["command"] for row in result["harbor_executions"]] == ["printf ok"]


@pytest.mark.parametrize("argument", ["9" * 5000, "[" * 5000 + "]" * 5000])
def test_bad_encoded_arguments_do_not_drop_valid_calls(runner: Any, argument: str) -> None:
    reply = {"meta": {"toolCalls": [
        {"name": "exec", "arguments": argument},
        {"name": "exec", "arguments": {"command": "printf valid"}},
    ]}}
    result, _ = _run_loop(runner, [(0, json.dumps(reply), ""), _reply("TASK_COMPLETE")])
    assert result["returncode"] == 0
    assert [row["command"] for row in result["harbor_executions"]] == ["printf valid"]


def test_log_metadata_does_not_hide_commands_or_session(runner: Any) -> None:
    warning = '{"level":"warn","meta":{"retry":1},"message":"retrying"}'
    _, reply, _ = _reply("```bash\nprintf done\n```")
    result, commands = _run_loop(
        runner, [(0, warning, reply), _reply("TASK_COMPLETE")],
    )
    assert result["returncode"] == 0
    assert len(result["harbor_executions"]) == 1
    assert commands[1][commands[1].index("--session-id") + 1] == "fixture-session"
    assert runner.OpenClawExternalAgent._try_parse_json(warning + "\n" + reply) == json.loads(reply)


@pytest.mark.parametrize("failure", [False, True])
def test_decisive_envelope_stops_decoding(
    runner: Any, monkeypatch: pytest.MonkeyPatch, failure: bool
) -> None:
    seen = []
    original = runner._reply_object

    def record(pairs):
        data = original(pairs)
        if "seq" in data:
            seen.append(data["seq"])
        return data

    monkeypatch.setattr(runner, "_reply_object", record)
    result = {"meta": {"stopReason": "length"}} if failure else {"payloads": [{"text": "done"}]}
    expected = {"seq": 2, **result}
    lines = ['{"seq":1,"level":"info"}', json.dumps(expected), '{"seq":3,"level":"debug"}']
    stderr = '{"seq":4,"payloads":[{"text":"later reply"}]}'
    parse = runner.OpenClawExternalAgent._parse_openclaw_response
    assert parse("\n".join(lines), stderr) == expected
    assert seen == [1, 2]


def test_first_fallback_survives_later_ties(runner: Any) -> None:
    parse = runner.OpenClawExternalAgent._parse_openclaw_response
    first = {"meta": {"agentMeta": {"sessionId": "first"}}}
    later = {"meta": {"agentMeta": {"sessionId": "later"}}}
    log = '{}\n{"level":"info"}\n{"meta":{"retry":1}}\n'
    assert parse(log + json.dumps(first), json.dumps(later)) == first
    assert parse(log, json.dumps(later)) == later
    assert parse("{}", "") == {}
    assert parse("", "") is None


def test_meta_only_assistant_text_outranks_generic_log_metadata(runner: Any) -> None:
    warning = '{"meta":{"retry":1}}'
    reply = {"meta": {"finalAssistantVisibleText": "TASK_COMPLETE"}}
    parse = runner.OpenClawExternalAgent._parse_openclaw_response
    assert parse(warning, json.dumps(reply)) == reply
    assert parse(warning, "") == json.loads(warning)


@pytest.mark.skipif(os.name != "posix", reason="requires an executable CLI stub")
def test_trial_profile_paths_reach_cli_and_retry(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".openclaw-fixture").mkdir()
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "host"))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("OPENCLAW_NO_OUTPUT_TIMEOUT", "10")
    cli = tmp_path / "openclaw"
    cli.write_text(
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

log = Path(__file__).with_name("calls")
first = not log.exists()
with log.open("a") as out:
    print(json.dumps([os.getenv(k) for k in (
        "OPENCLAW_STATE_DIR", "OPENCLAW_CONFIG_PATH", "TRIAL_TAG"
    )]), file=out)
if first:
    print("no stdout for 1s (likely API hang)", file=sys.stderr)
    sys.exit(1)
print('{{"meta":{{"aborted":true}}}}')
""",
        encoding="utf-8",
    )
    cli.chmod(0o700)
    overrides = {"OPENCLAW_CONFIG_PATH": str(tmp_path / "shared.json"), "TRIAL_TAG": "ok"}
    agent = runner.OpenClawExternalAgent(extra_env=overrides)
    agent._profile_name = "fixture"
    result = asyncio.run(agent._run_agent_loop("task", object()))
    profile = Path(result["openclaw_profile_dir"])
    assert profile != tmp_path / ".openclaw-fixture"
    calls = (tmp_path / "calls").read_text().splitlines()
    expected = [str(profile), str(profile / "openclaw.json"), "ok"]
    assert [json.loads(line) for line in calls] == [expected, expected]
    assert os.environ["OPENCLAW_STATE_DIR"] == str(tmp_path / "host")
    assert agent._extra_env == overrides


@pytest.mark.parametrize("diagnostic", ["TASK_COMPLETE", "```bash\nprintf stale\n```"])
def test_error_payload_cannot_direct_trial(
    runner: Any, monkeypatch: pytest.MonkeyPatch, diagnostic: str
) -> None:
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "4")
    error = {
        "payloads": [{"isError": True, "text": diagnostic}],
        "meta": {"finalAssistantVisibleText": diagnostic},
    }
    result, calls = _run_loop(runner, [
        _reply("```bash\nprintf first\n```"),
        (0, json.dumps(error), ""),
        _reply("```bash\nprintf next\n```"),
        _reply("TASK_COMPLETE"),
    ])
    assert [row["command"] for row in result["harbor_executions"]] == ["printf first", "printf next"]
    assert len(calls) == 4
    assert result["returncode"] == 0


def test_final_message_uses_only_the_successful_payload(runner: Any) -> None:
    mixed = {
        "payloads": [
            {"isError": True, "text": "retry failed"},
            {"text": "TASK_COMPLETE"},
        ],
        "meta": {"finalAssistantVisibleText": "retry failed"},
    }
    result, _ = _run_loop(runner, [
        _reply("```bash\nprintf ok\n```"),
        (0, json.dumps(mixed), ""),
    ])
    context = types.SimpleNamespace()
    runner.OpenClawExternalAgent()._populate_context(context, result)
    assert result["returncode"] == 0
    assert context.metadata["final_message"] == "TASK_COMPLETE"
    assert json.loads(context.metadata["stdout"]) == mixed


def test_error_payload_keeps_successful_sibling(runner: Any) -> None:
    stale = {"type": "toolCall", "name": "exec", "arguments": {"command": "printf stale"}}
    mixed = {
        "payloads": [
            {"isError": True, "content": [stale]},
            {"isError": False, "text": "```bash\nprintf ok\n```"},
        ],
        "meta": {"toolCalls": [stale], "agentMeta": {"sessionId": "kept"}},
    }
    result, calls = _run_loop(runner, [(0, json.dumps(mixed), ""), _reply("TASK_COMPLETE")])
    assert [row["command"] for row in result["harbor_executions"]] == ["printf ok"]
    assert calls[1][calls[1].index("--session-id") + 1] == "kept"


def test_visible_content_blocks_drive_the_trial(runner: Any) -> None:
    def reply(text: str) -> tuple[int, str, str]:
        content = [
            {"type": "thinking", "text": "```bash\nprintf hidden\n```"},
            {"type": "text", "text": text},
        ]
        return 0, json.dumps({"payloads": [{"content": content}]}), ""

    result, calls = _run_loop(runner, [
        reply("```bash\nprintf visible\n```"),
        reply("TASK_COMPLETE"),
        _reply("unexpected"),
    ])
    assert len(calls) == 2
    assert result["returncode"] == 0
    assert [row["command"] for row in result["harbor_executions"]] == ["printf visible"]
    context = types.SimpleNamespace()
    runner.OpenClawExternalAgent()._populate_context(context, result)
    assert context.metadata["final_message"] == "TASK_COMPLETE"


def test_content_does_not_repeat_flat_text(runner: Any) -> None:
    item = {"text": "ok", "content": [{"type": "text", "text": "ok"}]}
    assert runner.OpenClawExternalAgent._extract_final_text({"payloads": [item]}) == "ok"


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("raw", ["TASK_COMPLETE", "```bash\nprintf draft\n```"])
def test_visible_payload_controls_the_turn_before_raw_text(
    runner: Any, structured: bool, raw: str
) -> None:
    visible = "```bash\nprintf verified\n```"
    payload = (
        {"content": [{"type": "text", "text": visible}]}
        if structured
        else {"text": visible}
    )
    reply = {"meta": {"finalAssistantRawText": raw}, "payloads": [payload]}
    final = {
        "meta": {"finalAssistantRawText": "draft", "finalAssistantVisibleText": " "},
        "payloads": [{"text": "Verified. TASK_COMPLETE"}],
    }
    result, calls = _run_loop(
        runner,
        [
            _reply("```bash\nprintf first\n```"),
            (0, json.dumps(reply), ""),
            (0, json.dumps(final), ""),
        ],
    )
    assert [r["command"] for r in result["harbor_executions"]] == [
        "printf first",
        "printf verified",
    ]
    assert len(calls) == 3
    assert result["returncode"] == 0
    context = types.SimpleNamespace()
    runner.OpenClawExternalAgent()._populate_context(context, result)
    assert context.metadata["final_message"] == "Verified. TASK_COMPLETE"
    assert json.loads(context.metadata["stdout"]) == final


def test_visible_metadata_and_raw_only_fallback(runner: Any) -> None:
    first = {
        "meta": {"finalAssistantVisibleText": "```sh\nprintf visible\n```"},
        "payloads": [{"text": "```sh\nprintf other\n```"}],
    }
    second = {
        "meta": {"finalAssistantRawText": "```sh\nprintf raw\n```"},
        "payloads": [{"text": "  "}],
    }
    result, _ = _run_loop(
        runner,
        [
            (0, json.dumps(first), ""),
            (0, json.dumps(second), ""),
            _reply("TASK_COMPLETE"),
        ],
    )
    assert [r["command"] for r in result["harbor_executions"]] == [
        "printf visible",
        "printf raw",
    ]


@pytest.mark.parametrize("structured", [True, False])
def test_split_command_keeps_heredoc_indentation(runner: Any, structured: bool) -> None:
    lines = ["```bash\npython - <<'PY'\nif True:", "    print('ok')", "PY\n```"]
    if structured:
        payloads = [{"content": [{"type": "text", "text": line} for line in lines]}]
    else:
        payloads = [{"text": line} for line in lines]
    result, _ = _run_loop(
        runner, [(0, json.dumps({"payloads": payloads}), ""), _reply("TASK_COMPLETE")]
    )
    assert [row["command"] for row in result["harbor_executions"]] == [
        "python - <<'PY'\nif True:\n    print('ok')\nPY"
    ]


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (["Subject: demo\n\n", "body"], "Subject: demo\n\nbody"),
        (["Subject: demo", "\r\n\r\nbody"], "Subject: demo\n\nbody"),
        (["Subject: demo", "   ", "body"], "Subject: demo\n   \nbody"),
        (["Subject: demo", "", "body"], "Subject: demo\n\nbody"),
        (["Subject: demo\n", "body"], "Subject: demo\nbody"),
    ],
)
def test_split_heredoc_preserves_data_lines(
    runner: Any, structured: bool, lines: list[str], expected: str
) -> None:
    parts = ["```bash\ncat > mail.eml <<'EOF'", *lines, "EOF\n```"]
    if structured:
        blocks = [{"type": "text", "text": part} for part in parts]
        payloads = [{"text": "", "content": blocks}]
    else:
        payloads = [{"text": part} for part in parts]
    result, _ = _run_loop(
        runner, [(0, json.dumps({"payloads": payloads}), ""), _reply("TASK_COMPLETE")]
    )
    assert [row["command"] for row in result["harbor_executions"]] == [
        f"cat > mail.eml <<'EOF'\n{expected}\nEOF"
    ]


def test_empty_placeholder_does_not_detach_a_negative_status(runner: Any) -> None:
    reply = {"payloads": [{"text": "TASK_COMPLETE:"}, {"text": ""}, {"text": "false"}]}
    result, calls = _run_loop(
        runner,
        [
            _reply("```bash\nprintf first\n```"),
            (0, json.dumps(reply), ""),
            _reply("TASK_COMPLETE"),
        ],
    )
    assert result["returncode"] == 0
    assert len(calls) == 3


@pytest.mark.parametrize(
    "initial", [None, {}, {"sessionId": "  "}, {"sessionId": "bad\x00id"}]
)
@pytest.mark.parametrize("previous", [False, True])
def test_retry_prefers_a_usable_session_over_incomplete_metadata(
    runner: Any, initial: dict[str, str] | None, previous: bool
) -> None:
    log = json.dumps({"level": "debug", "meta": {"agentMeta": initial}})
    report = json.dumps({"meta": {"agentMeta": {"sessionId": "next"}}})
    timeout = (-9, "", f"{log}\n{report}\nno stdout for 1s (likely API hang)")
    done = (0, '{"payloads":[{"text":"TASK_COMPLETE"}]}', "")
    command = "```bash\nprintf ok\n```"
    turns = [_reply(command)] if previous else []
    turns.extend(
        [timeout, (0, json.dumps({"payloads": [{"text": command}]}), ""), done]
    )

    result, calls = _run_loop(
        runner, turns, session_files={"next.jsonl": 7, "fixture-session.jsonl": 91}
    )

    assert result["returncode"] == 0
    assert result["session_tokens"]["total_tokens"] == 7
    for call in calls[-2:]:
        assert call[call.index("--session-id") + 1] == "next"


def test_session_metadata_does_not_enable_retry_after_a_diagnostic(runner: Any) -> None:
    report = '{"meta":{"agentMeta":{"sessionId":"next"}}}'
    error = '{"payloads":[{"text":"try later","isError":true}]}'
    timeout = (-9, "", f"{report}\n{error}\nno stdout for 1s (likely API hang)")

    result, calls = _run_loop(runner, [timeout])

    assert len(calls) == 1
    assert result["returncode"] != 0
    assert result["parsed_json"] == json.loads(error)


@pytest.mark.parametrize("previous", [False, True])
@pytest.mark.parametrize("retry_id", [None, "fixture-session"])
def test_retry_resumes_session_reported_before_timeout(
    runner: Any, previous: bool, retry_id: str | None
) -> None:
    def turn(sid: str | None, text: str) -> tuple[int, str, str]:
        meta = {"agentMeta": {"sessionId": sid}}
        return 0, json.dumps({"meta": meta, "payloads": [{"text": text}]}), ""

    command = "```bash\nprintf ok\n```"
    report = json.dumps({"meta": {"agentMeta": {"sessionId": " next "}}})
    timeout = (-9, "", report + "\nno stdout for 1s (likely API hang)")
    replies = [_reply(command)] if previous else []
    replies.extend([timeout, turn(retry_id, command), turn(None, "TASK_COMPLETE")])
    result, calls = _run_loop(
        runner, replies, session_files={"next.jsonl": 7, "fixture-session.jsonl": 91}
    )
    original, retry, followup = calls[-3:]
    assert retry[-2:] == original[-2:]
    assert retry.count("--session-id") == 1
    assert retry[retry.index("--session-id") + 1] == "next"
    expected = retry_id or "next"
    assert followup[followup.index("--session-id") + 1] == expected
    assert result["session_tokens"]["session_file"] == f"{expected}.jsonl"


@pytest.mark.parametrize("large", ["9" * 5000, "[" * 5000 + "0" + "]" * 5000])
@pytest.mark.parametrize("container", ["object", "array"])
@pytest.mark.parametrize("stderr", [False, True])
def test_limited_history_does_not_finish_the_current_turn(
    runner: Any, large: str, container: str, stderr: bool
) -> None:
    stale = json.dumps({"payloads": [{"text": "TASK_COMPLETE"}]})
    label = json.dumps('diagnostic "example"}] ' + "\\")
    if container == "object":
        record = (
            '{"data":' + large + ', "label":' + label + ',\n "previous":' + stale + "}"
        )
    else:
        record = "[" + large + ", " + label + ",\n " + stale + "]"
    log = "[debug] " + record
    _, reply, _ = _reply("```bash\nprintf current\n```")
    turn = (0, log, reply) if stderr else (0, log + "\n[info] " + reply, "")
    result, calls = _run_loop(
        runner, [_reply("```bash\nprintf first\n```"), turn, _reply("TASK_COMPLETE")]
    )
    assert result["returncode"] == 0
    assert len(calls) == 3
    assert [row["command"] for row in result["harbor_executions"]] == [
        "printf first",
        "printf current",
    ]


def test_limited_history_keeps_reply_after_record_on_same_line(runner: Any) -> None:
    log = '{"debug":' + "9" * 5000 + "} "
    _, reply, _ = _reply("TASK_COMPLETE")
    assert runner.OpenClawExternalAgent._try_parse_json(log + reply) == json.loads(
        reply
    )


def test_clipped_log_lines_do_not_rescan_the_tail(
    runner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = runner.OpenClawExternalAgent
    reads = 0

    class CountedText(str):
        def strip(self, chars=None):
            return CountedText(super().strip(chars))

        def __getitem__(self, index):
            nonlocal reads
            reads += 1
            return super().__getitem__(index)

    # Count scanner work rather than asserting a wall-clock limit.
    monkeypatch.setattr(agent, "_strip_ansi", staticmethod(CountedText))
    prefix = '[warn] {"detail":\n'
    history = '[{"payloads":[{"text":"TASK_COMPLETE"}]},]\n'
    _, reply, _ = _reply("current")
    log = prefix * 64 + history + reply
    assert agent._try_parse_json(log) == json.loads(reply)
    assert reads <= 3 * len(log)


def test_limited_history_truncated_before_a_new_line_preserves_recovery(
    runner: Any,
) -> None:
    log = '{"debug":' + "9" * 5000 + "\n"
    _, reply, _ = _reply("TASK_COMPLETE")
    assert runner.OpenClawExternalAgent._try_parse_json(log + reply) == json.loads(
        reply
    )


@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize("stderr", [False, True])
def test_trailing_comma_in_history_cannot_finish_the_turn(
    runner: Any, array: bool, stderr: bool
) -> None:
    stale = json.dumps({"payloads": [{"text": "TASK_COMPLETE"}]})
    label = json.dumps('history "example"}] ')
    if array:
        log = f"[{label},\n{stale},]"
    else:
        log = f'{{"label":{label},\n"previous":{stale},}}'
    _, reply, _ = _reply("```bash\nprintf current\n```")
    turn = (0, log, reply) if stderr else (0, f"[debug] {log} [info] {reply}", "")
    result, calls = _run_loop(
        runner, [_reply("```bash\nprintf first\n```"), turn, _reply("TASK_COMPLETE")]
    )
    assert result["returncode"] == 0
    assert len(calls) == 3
    assert [row["command"] for row in result["harbor_executions"]] == [
        "printf first",
        "printf current",
    ]


def test_malformed_history_alone_cannot_mask_missing_reply(runner: Any) -> None:
    log = '[{"payloads":[{"text":"TASK_COMPLETE"}]},]'
    result, _ = _run_loop(runner, [_reply("```bash\nprintf first\n```"), (0, log, "")])
    assert result["returncode"] != 0
    assert "missing OpenClaw JSON reply" in result["stderr"]


@pytest.mark.parametrize("prefix", ["[info] ", "{retry: 1} ", '{"partial":\n'])
def test_noisy_prefix_still_allows_a_top_level_reply(runner: Any, prefix: str) -> None:
    _, reply, _ = _reply("TASK_COMPLETE")
    parsed = runner.OpenClawExternalAgent._try_parse_json(prefix + reply)
    assert parsed == json.loads(reply)
