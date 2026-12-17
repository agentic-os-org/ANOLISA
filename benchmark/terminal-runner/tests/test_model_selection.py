"""Cover Harbor model selection through an external OpenClaw trial."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest


HOST_MODEL = "openai/host"
TRIAL_MODEL = "openai/trial"


@pytest.mark.parametrize(
    ("host_model", "requested", "expected"),
    [
        (HOST_MODEL, TRIAL_MODEL, TRIAL_MODEL),
        (
            {"primary": HOST_MODEL, "fallbacks": ["openai/backup"]},
            TRIAL_MODEL,
            {"primary": TRIAL_MODEL, "fallbacks": ["openai/backup"]},
        ),
        (None, TRIAL_MODEL, {"primary": TRIAL_MODEL}),
        (HOST_MODEL, None, HOST_MODEL),
    ],
    ids=["string-default", "ordered-fallbacks", "no-default", "no-override"],
)
def test_run_selects_the_model_in_the_trial_profile(
    runner: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_model: str | dict[str, Any] | None,
    requested: str | None,
    expected: str | dict[str, Any],
) -> None:
    host = tmp_path / ".openclaw" / "openclaw.json"
    host.parent.mkdir()
    models = {HOST_MODEL: {"alias": "host"}}
    if isinstance(host_model, dict):
        models[TRIAL_MODEL] = {"alias": "candidate"}
    defaults: dict[str, Any] = {"models": models}
    if host_model is not None:
        defaults["model"] = host_model
    original = json.dumps({"agents": {"defaults": defaults}})
    host.write_text(original, encoding="utf-8")

    agent = runner.OpenClawExternalAgent(
        logs_dir=tmp_path / "logs", model_name=requested
    )
    agent._profile_name = "trial"
    agent._harbor_container_id = "task-container"
    arguments: list[list[str]] = []
    replies = iter(["```bash\nprintf done\n```", "TASK_COMPLETE"])

    def invoke(
        cmd: list[str], extra_env: dict[str, str], cancelled: Any = None
    ) -> tuple[int, str, str]:
        arguments.append(cmd)
        reply = {
            "meta": {"agentMeta": {"sessionId": "trial-session"}},
            "payloads": [{"text": next(replies)}],
        }
        return 0, json.dumps(reply), ""

    monkeypatch.setattr(agent, "_sync_run_openclaw", invoke)
    execute = AsyncMock(
        return_value=SimpleNamespace(return_code=0, stdout="done", stderr="")
    )
    context = SimpleNamespace()
    asyncio.run(agent.run("Print done", SimpleNamespace(exec=execute), context))

    assert context.metadata["exit_code"] == 0
    execute.assert_awaited_once_with("printf done")
    assert len(arguments) == 2
    for cmd in arguments:
        assert cmd[cmd.index("--profile") + 1] == "trial"
        if requested:
            assert cmd[cmd.index("--model") + 1] == requested
        else:
            assert "--model" not in cmd

    profile = tmp_path / ".openclaw-trial" / "openclaw.json"
    actual = json.loads(profile.read_text(encoding="utf-8"))["agents"]["defaults"]
    assert actual["model"] == expected
    expected_models = dict(models)
    if requested:
        expected_models.setdefault(requested, {})
    assert actual["models"] == expected_models
    assert host.read_text(encoding="utf-8") == original
