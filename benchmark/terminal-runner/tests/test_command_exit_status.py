"""Exercise the command results that Harbor sends back to the model and records."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call

import pytest


@pytest.mark.parametrize(("first", "expected"), [
    ({"return_code": 23}, 23),
    ({"exit_code": 23}, 23),
    ({"returncode": 23}, 23),
    ({"return_code": None, "exit_code": 23}, 23),
    ({"return_code": "unknown", "returncode": "23"}, 23),
    ({}, -1),
    ({"return_code": False}, -1),
    ({"return_code": 0.5}, -1),
])
def test_run_reports_command_failures_and_recovery(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    first: dict[str, Any], expected: int
) -> None:
    agent = runner.OpenClawExternalAgent(logs_dir=tmp_path / "logs")
    agent._profile_name = "exit-status"
    agent._harbor_container_id = "trial"
    commands = ["printf first", "printf retry"]
    replies = iter(
        [f"```bash\n{command}\n```" for command in commands] + ["TASK_COMPLETE"]
    )
    prompts = []

    def invoke(
        argv: list[str], extra_env: dict[str, str], cancelled: Any = None
    ) -> tuple[int, str, str]:
        prompts.append(argv[argv.index("--message") + 1])
        return 0, json.dumps({"payloads": [{"text": next(replies)}]}), ""

    monkeypatch.setattr(agent, "_sync_run_openclaw", invoke)
    success_field = next(iter(first), "return_code")
    execute = AsyncMock(
        side_effect=[
            SimpleNamespace(**first, stdout="partial", stderr="failed"),
            SimpleNamespace(**{success_field: 0}, stdout="recovered", stderr=""),
        ]
    )
    context = SimpleNamespace()
    asyncio.run(agent.run("Complete the task", SimpleNamespace(exec=execute), context))

    assert execute.await_args_list == [call(command) for command in commands]
    assert (
        f"Command: printf first\nExit code: {expected}\nOutput:\npartial\nErrors:\nfailed"
        in prompts[1]
    )
    assert "Command: printf retry\nExit code: 0\nOutput:\nrecovered" in prompts[2]
    assert context.metadata["harbor_executions"] == [
        {
            "command": commands[0],
            "returncode": expected,
            "stdout": "partial",
            "stderr": "failed",
        },
        {"command": commands[1], "returncode": 0, "stdout": "recovered", "stderr": ""},
    ]
    assert context.metadata["exit_code"] == 0


@pytest.mark.parametrize("bad", ["printf \x00", "printf \ud800"])
@pytest.mark.parametrize("structured", [True, False])
def test_invalid_command_batch_never_runs_a_partial_turn(
    runner: Any, bad: str, structured: bool
) -> None:
    commands = ["printf first", bad]
    if structured:
        reply = {"meta": {"toolCalls": [
            {"name": "exec", "arguments": {"command": cmd}} for cmd in commands
        ]}}
    else:
        reply = {"payloads": [{"text": "".join(
            "```bash\n" + cmd + "\n```\n" for cmd in commands
        )}]}
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "invalid-command"
    agent._run_openclaw = AsyncMock(side_effect=[
        (0, json.dumps(reply), ""),
        (0, '{"payloads":[{"text":"TASK_COMPLETE"}]}', ""),
    ])
    execute = AsyncMock(return_value=SimpleNamespace(return_code=0))
    result = asyncio.run(agent._run_agent_loop("task", SimpleNamespace(exec=execute)))
    execute.assert_not_awaited()
    agent._run_openclaw.assert_awaited_once()
    assert result["returncode"] != 0
    assert "invalid command" in result["stderr"]
    assert result["harbor_executions"] == []


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("suffix", ["\\ ", "\\\t", "\u00a0"])
def test_literal_argument_whitespace_reaches_harbor(
    runner: Any, structured: bool, suffix: str
) -> None:
    command = "printf '<%s>' report" + suffix
    reply: dict[str, Any]
    if structured:
        arguments = json.dumps({"command": command})
        reply = {"meta": {"toolCalls": [{"name": "exec", "arguments": arguments}]}}
    else:
        reply = {"payloads": [{"text": f"```bash\n{command}\n```"}]}
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "literal-whitespace"
    agent._run_openclaw = AsyncMock(
        side_effect=[
            (0, json.dumps(reply), ""),
            (0, '{"payloads":[{"text":"TASK_COMPLETE"}]}', ""),
        ]
    )
    execute = AsyncMock(return_value=SimpleNamespace(return_code=0))
    result = asyncio.run(agent._run_agent_loop("task", SimpleNamespace(exec=execute)))
    execute.assert_awaited_once_with(command)
    assert result["returncode"] == 0
    assert result["harbor_executions"][0]["command"] == command
    argv = agent._run_openclaw.await_args.args[0]
    assert f"Command: {command}\nExit code: 0" in argv[argv.index("--message") + 1]


def test_padding_does_not_duplicate_a_mirrored_call(runner: Any) -> None:
    def tool(command: str) -> dict[str, Any]:
        return {"id": "1", "name": "exec", "arguments": {"command": command}}

    reply = {"meta": {"toolCalls": [tool("ls"), tool(" ls  "), tool(" \t ")]}}
    agent = runner.OpenClawExternalAgent()
    assert agent._extract_toolcall_commands(reply) == ["ls"]
    assert agent._extract_commands_from_text("```bash\n \t \n```") == []


def test_turn_reuses_command_parsing_for_logging(
    runner: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    agent = runner.OpenClawExternalAgent()
    agent._profile_name = "command-parsing"
    decode = Mock(wraps=runner._command_from_tool_entry)
    fences = Mock(wraps=agent._extract_commands_from_text)
    monkeypatch.setattr(runner, "_command_from_tool_entry", decode)
    monkeypatch.setattr(agent, "_extract_commands_from_text", fences)
    caplog.set_level("INFO", logger=agent.logger.name)

    def reply(text: str, **meta: Any) -> tuple[int, str, str]:
        return 0, json.dumps({"meta": meta, "payloads": [{"text": text}]}), ""

    example = "```bash\nprintf ignored\n```"
    command = "```bash\nprintf second\n```"
    tool = {"name": "exec", "arguments": json.dumps({"command": "printf first"})}
    agent._run_openclaw = AsyncMock(
        side_effect=[
            reply(example, toolCalls=[tool]),
            reply(command),
            reply("TASK_COMPLETE"),
        ]
    )
    execute = AsyncMock(return_value=SimpleNamespace(return_code=0))
    result = asyncio.run(agent._run_agent_loop("task", SimpleNamespace(exec=execute)))

    assert result["returncode"] == 0
    assert execute.await_args_list == [call("printf first"), call("printf second")]
    assert "[toolCall=1 bash=1]" in caplog.text
    assert "[toolCall=0 bash=1]" in caplog.text
    decode.assert_called_once()
    assert fences.call_args_list == [call(example), call(command), call("TASK_COMPLETE")]
