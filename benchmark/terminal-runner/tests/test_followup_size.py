"""Exercise the complete feedback argument sent to the next OpenClaw turn."""

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest


@pytest.mark.parametrize(
    ("count", "char", "oversize", "long_command"),
    [
        (55, "a", False, False),
        (64, "a", True, False),
        (22, "页", True, False),
        (17, "🟢", True, False),
        (55, "a", True, True),
    ],
)
def test_batch_feedback_fits_one_argument(
    runner: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    char: str,
    oversize: bool,
    long_command: bool,
) -> None:
    agent = runner.OpenClawExternalAgent(logs_dir=tmp_path / "logs")
    agent._profile_name = "batch"
    agent._harbor_container_id = "trial"
    commands = [f"cat /app/report-{i:02d}.txt" for i in range(count)]
    if long_command:
        commands[0] = "printf start" + "x" * 50000 + "finish"
    replies = iter(
        ["\n".join(f"```bash\n{cmd}\n```" for cmd in commands), "TASK_COMPLETE"]
    )
    prompts = []

    def invoke(argv: list[str], *_: object) -> tuple[int, str, str]:
        prompts.append(argv[argv.index("--message") + 1])
        return 0, json.dumps({"payloads": [{"text": next(replies)}]}), ""

    monkeypatch.setattr(agent, "_sync_run_openclaw", invoke)
    output = char * 2000
    execute = AsyncMock(
        side_effect=[
            SimpleNamespace(return_code=i, stdout=output, stderr=f"error-{i}")
            for i in range(count)
        ]
    )
    context = SimpleNamespace()
    asyncio.run(agent.run("Collect reports", SimpleNamespace(exec=execute), context))

    feedback = prompts[1]
    assert len(feedback.encode()) < 128 * 1024
    assert feedback.endswith("or say TASK_COMPLETE if done.")
    assert ("[truncated]" in feedback) == oversize
    assert "\ufffd" not in feedback
    for i, command in enumerate(commands):
        if long_command and i == 0:
            assert "Command: printf start" in feedback
            assert "finish\nExit code: 0\n" in feedback
        else:
            assert f"Command: {command}\nExit code: {i}\n" in feedback
        assert f"Errors:\nerror-{i}" in feedback
    if not oversize or long_command:
        assert feedback.count(output) == count
    assert execute.await_count == count
    records = context.metadata["harbor_executions"]
    assert [r["command"] for r in records] == commands
    assert [r["stdout"] for r in records] == [output] * count


def test_followup_reserves_the_terminator(runner: Any, tmp_path: Path) -> None:
    agent = runner.OpenClawExternalAgent(logs_dir=tmp_path / "logs")
    result = {"command": "", "returncode": 0, "stdout": "", "stderr": ""}
    overhead = len(agent._build_followup_instruction([result]).encode())
    result["command"] = "a" * (131071 - overhead)
    exact = agent._build_followup_instruction([result])
    assert len(exact.encode()) == 131071
    assert "[truncated]" not in exact
    result["command"] += "b"
    over = agent._build_followup_instruction([result])
    assert len(over.encode()) <= 131071
    assert "[truncated]" in over


def test_command_labels_alone_exceed_budget(runner: Any, tmp_path: Path) -> None:
    agent = runner.OpenClawExternalAgent(logs_dir=tmp_path / "logs")
    results = [
        {"command": f"echo {i}", "returncode": 0, "stdout": "页", "stderr": ""}
        for i in range(3000)
    ]
    feedback = agent._build_followup_instruction(results)
    assert len(feedback.encode()) <= 131071
    assert "Command: echo 0\n" in feedback
    assert "[truncated]" in feedback
    assert "Command: echo 2999\n" in feedback
    assert feedback.endswith("or say TASK_COMPLETE if done.")


@pytest.mark.parametrize("on_stderr", [False, True])
@pytest.mark.parametrize("escaped", [False, True])
def test_matching_log_echo_uses_the_reply_stream(
    runner: Any, on_stderr: bool, escaped: bool
) -> None:
    agent = runner.OpenClawExternalAgent(
        extra_env={
            "OPENCLAW_MAX_STDOUT_BYTES": "65536",
            "OPENCLAW_MAX_STDERR_BYTES": "4096",
        }
    )
    meta = {"finalPromptText": "collect 页"}
    reply = {"payloads": [{"text": "commands"}], "meta": meta}
    data = json.dumps(reply, ensure_ascii=escaped)
    log = json.dumps({"level": "debug", "meta": meta}, ensure_ascii=not escaped)
    stdout, stderr = (log, data) if on_stderr else (data, log)
    parsed = agent._parse_openclaw_response(stdout, stderr)
    assert parsed == reply

    cap = 4096 if on_stderr else 65536
    overhead = len(json.dumps({**reply, "meta": {"finalPromptText": ""}}).encode())
    assert agent._echo_budget(parsed, stdout, stderr) == (
        (cap - overhead) * 7 // 8,
        escaped,
    )


@pytest.mark.parametrize("stream", ["STDOUT", "STDERR"])
@pytest.mark.parametrize("batches", [(22,), (22, 36)])
@pytest.mark.parametrize(
    ("field", "cap"),
    [("页" * 2000, 102400), ('"\\\n' * 600, 65536)],
)
@pytest.mark.parametrize("trial_override", [False, True])
@pytest.mark.parametrize("encoding", ["literal", "escaped", "uppercase"])
def test_echoed_feedback_leaves_room_for_reply(
    runner: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream: str,
    batches: tuple[int, ...],
    field: str,
    cap: int,
    trial_override: bool,
    encoding: str,
) -> None:
    key = f"OPENCLAW_MAX_{stream}_BYTES"
    extra = {key: str(cap)} if trial_override else {}
    agent = runner.OpenClawExternalAgent(logs_dir=tmp_path / "logs", extra_env=extra)
    agent._profile_name = "echo"
    agent._harbor_container_id = "trial"
    monkeypatch.setenv(key, str(2 * cap if trial_override else cap))
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", str(len(batches) + 1))
    commands = [
        [f"cat round-{n}/report-{i}" for i in range(count)]
        for n, count in enumerate(batches)
    ]
    prompts = []

    def invoke(argv: list[str], *_: object) -> tuple[int, str, str]:
        prompts.append(argv[argv.index("--message") + 1])
        turn = len(prompts) - 1
        reply = "TASK_COMPLETE"
        if turn < len(commands):
            reply = "\n".join(f"```bash\n{cmd}\n```" for cmd in commands[turn])
        result = {
            "payloads": [{"text": reply}],
            "meta": {"finalPromptText": prompts[-1], "systemPromptReport": "x" * 24000},
        }
        data = json.dumps(result, ensure_ascii=encoding != "literal")
        if encoding == "uppercase":
            data = re.sub(
                r"\\u[0-9a-f]{4}", lambda m: m[0][:2] + m[0][2:].upper(), data
            )
        assert len(data.encode()) <= cap
        if stream == "STDERR":
            return 0, "log message", data
        return 0, data, "log message"

    monkeypatch.setattr(agent, "_sync_run_openclaw", invoke)
    execute = AsyncMock(return_value=SimpleNamespace(return_code=0, stdout=field, stderr=""))
    context = SimpleNamespace()
    asyncio.run(agent.run("Collect reports 📄", SimpleNamespace(exec=execute), context))

    assert len(prompts) == len(batches) + 1
    for prompt, batch in zip(prompts[1:], commands, strict=True):
        assert prompt.endswith("or say TASK_COMPLETE if done.")
        assert prompt.count("Command: ") == len(batch)
        assert prompt.count("[truncated]") == len(batch)
        for cmd in batch:
            assert f"Command: {cmd}\nExit code: 0\n" in prompt
    records = context.metadata["harbor_executions"]
    assert [r["command"] for r in records] == [cmd for batch in commands for cmd in batch]
    assert [r["stdout"] for r in records] == [field] * sum(batches)


def test_unrelated_prompt_text_cannot_select_the_wrong_stream(runner: Any) -> None:
    agent = runner.OpenClawExternalAgent(
        extra_env={"OPENCLAW_MAX_STDOUT_BYTES": "65536", "OPENCLAW_MAX_STDERR_BYTES": "4096"}
    )
    reply = {"meta": {"finalPromptText": "collect"}}
    stdout = json.dumps({"finalPromptText": "old", "label": "collect"})
    stderr = json.dumps(reply)
    overhead = len(stderr.encode()) - len("collect")
    assert agent._echo_budget(reply, stdout, stderr) == ((4096 - overhead) * 7 // 8, True)


def test_escaped_non_bmp_unicode_followup_stays_within_echo_budget(
    runner: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-BMP characters serialize as 12-byte JSON surrogate pairs under ensure_ascii."""
    agent = runner.OpenClawExternalAgent(logs_dir=tmp_path / "logs")
    results = [
        {
            "command": f"echo {i}",
            "returncode": 0,
            "stdout": "🟢" * 200,
            "stderr": "🚀" * 200,
        }
        for i in range(58)
    ]
    feedback = agent._build_followup_instruction(results, echo_budget=(6160, True))
    escaped_len = len(json.dumps(feedback, ensure_ascii=True).encode()) - 2
    assert escaped_len <= 6160
    assert "[truncated]" in feedback
    assert feedback.endswith("or say TASK_COMPLETE if done.")

    # End-to-end echo cap check: Turn 1 ASCII prompt forces conservative ensure_ascii=True
    # echo budgeting, and Turn 2 echoes finalPromptText with ensure_ascii=True.
    cap = 8192
    agent2 = runner.OpenClawExternalAgent(
        logs_dir=tmp_path / "logs-e2e",
        extra_env={"OPENCLAW_MAX_STDOUT_BYTES": str(cap)},
    )
    agent2._profile_name = "emoji-echo"
    agent2._harbor_container_id = "trial"
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "2")
    commands = [f"echo {i}" for i in range(58)]
    prompts: list[str] = []

    def invoke(argv: list[str], *_: object) -> tuple[int, str, str]:
        prompts.append(argv[argv.index("--message") + 1])
        reply = (
            "\n".join(f"```bash\n{cmd}\n```" for cmd in commands)
            if len(prompts) == 1
            else "TASK_COMPLETE"
        )
        data = json.dumps(
            {
                "payloads": [{"text": reply}],
                "meta": {"finalPromptText": prompts[-1]},
            },
            ensure_ascii=True,
        )
        assert len(data.encode()) <= cap
        return 0, data, ""

    monkeypatch.setattr(agent2, "_sync_run_openclaw", invoke)
    execute = AsyncMock(
        return_value=SimpleNamespace(
            return_code=0,
            stdout="🟢" * 200,
            stderr="🚀" * 200,
        )
    )
    context = SimpleNamespace()
    asyncio.run(agent2.run("Task: check", SimpleNamespace(exec=execute), context))
    assert len(prompts) == 2
    assert prompts[1].endswith("or say TASK_COMPLETE if done.")


@pytest.mark.parametrize("stream", ["STDOUT", "STDERR"])
@pytest.mark.parametrize("mixed", [False, True])
def test_repeated_prompt_on_one_stream_fits_the_next_turn(
    runner: Any, stream: str, mixed: bool
) -> None:
    cap = 4096
    agent = runner.OpenClawExternalAgent(
        extra_env={f"OPENCLAW_MAX_{stream}_BYTES": str(cap)}
    )

    def output(prompt: str) -> str:
        meta = {"finalPromptText": prompt}
        log = json.dumps({"level": "debug", "meta": meta}, ensure_ascii=False)
        reply = json.dumps(
            {"payloads": [{"text": "ok"}], "meta": meta}, ensure_ascii=mixed
        )
        return log + "\n" + reply

    data = output("collect 页")
    streams = (data, "") if stream == "STDOUT" else ("", data)
    reply = agent._parse_openclaw_response(*streams)
    budget = agent._echo_budget(reply, *streams)
    results = [
        {"command": "cat report", "returncode": 0, "stdout": "页" * 2000, "stderr": ""}
    ]
    feedback = agent._build_followup_instruction(results, echo_budget=budget)

    assert "Command: cat report" in feedback
    assert len(output(feedback).encode()) <= cap
    assert budget == ((cap - len(output("").encode())) * 7 // 16, mixed)
