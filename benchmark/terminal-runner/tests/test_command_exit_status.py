"""Exercise the command results that Harbor sends back to the model and records."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, call

import pytest


@pytest.mark.parametrize("status_field", ["return_code", "exit_code", "returncode"])
def test_run_reports_command_failures_and_recovery(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status_field: str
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
    execute = AsyncMock(
        side_effect=[
            SimpleNamespace(**{status_field: 23}, stdout="partial", stderr="failed"),
            SimpleNamespace(**{status_field: 0}, stdout="recovered", stderr=""),
        ]
    )
    context = SimpleNamespace()
    asyncio.run(agent.run("Complete the task", SimpleNamespace(exec=execute), context))

    assert execute.await_args_list == [call(command) for command in commands]
    assert (
        "Command: printf first\nExit code: 23\nOutput:\npartial\nErrors:\nfailed"
        in prompts[1]
    )
    assert "Command: printf retry\nExit code: 0\nOutput:\nrecovered" in prompts[2]
    assert context.metadata["harbor_executions"] == [
        {
            "command": commands[0],
            "returncode": 23,
            "stdout": "partial",
            "stderr": "failed",
        },
        {"command": commands[1], "returncode": 0, "stdout": "recovered", "stderr": ""},
    ]
    assert context.metadata["exit_code"] == 0
