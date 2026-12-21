"""Cover Harbor model selection through an external OpenClaw trial."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest


HOST_MODEL = "openai/host"
TRIAL_MODEL = "openai/trial"


@pytest.mark.parametrize("supports_model_option", [True, False])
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
    supports_model_option: bool,
) -> None:
    host = tmp_path / ".openclaw" / "openclaw.json"
    host.parent.mkdir()
    models = {HOST_MODEL: {"alias": "host"}}
    if isinstance(host_model, dict):
        models[TRIAL_MODEL] = {"alias": "candidate"}
    defaults: dict[str, Any] = {"models": models}
    if host_model is not None:
        defaults["model"] = host_model
    main_model = {"primary": HOST_MODEL, "fallbacks": ["openai/agent-backup"]}
    other_agent = {"id": "other", "model": "openai/other"}
    original = json.dumps({"agents": {
        "defaults": defaults,
        "list": [{"id": "main", "model": main_model}, other_agent],
    }})
    host.write_text(original, encoding="utf-8")

    agent = runner.OpenClawExternalAgent(
        logs_dir=tmp_path / "logs", model_name=requested
    )
    agent._profile_name = "trial"
    agent._harbor_container_id = "task-container"
    arguments: list[list[str]] = []
    replies = iter(["```bash\nprintf done\n```", "TASK_COMPLETE"])

    def invoke(cmd: list[str], extra_env: dict[str, str]) -> tuple[int, str, str]:
        arguments.append(cmd)
        if not supports_model_option and "--model" in cmd:
            return 1, "", "error: unknown option '--model'\n"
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
    legacy_retry = bool(requested and not supports_model_option)
    assert len(arguments) == 2 + legacy_retry
    for cmd in arguments:
        assert cmd[cmd.index("--profile") + 1] == "trial"
    if legacy_retry:
        assert arguments[0][arguments[0].index("--model") + 1] == requested
        option = arguments[0].index("--model")
        assert arguments[1] == arguments[0][:option] + arguments[0][option + 2:]
    for cmd in arguments[int(legacy_retry):]:
        if requested and supports_model_option:
            assert cmd[cmd.index("--model") + 1] == requested
        else:
            assert "--model" not in cmd

    profile = tmp_path / ".openclaw-trial" / "openclaw.json"
    agents = json.loads(profile.read_text(encoding="utf-8"))["agents"]
    actual = agents["defaults"]
    assert actual["model"] == expected
    assert agents["list"] == [
        {"id": "main", "model": {**main_model, "primary": requested or HOST_MODEL}},
        other_agent,
    ]
    expected_models = dict(models)
    if requested:
        expected_models.setdefault(requested, {})
    assert actual["models"] == expected_models
    assert host.read_text(encoding="utf-8") == original


def test_model_override_does_not_retry_other_cli_errors(runner: Any, tmp_path: Path) -> None:
    agent = runner.OpenClawExternalAgent(logs_dir=tmp_path / "logs", model_name=TRIAL_MODEL)
    invoke = Mock(return_value=(1, "", "error: unknown option '--thinking'"))
    agent._sync_run_openclaw = invoke
    execute = AsyncMock()
    context = SimpleNamespace()

    with pytest.raises(RuntimeError, match="unknown option '--thinking'"):
        asyncio.run(agent.run("Print done", SimpleNamespace(exec=execute), context))

    invoke.assert_called_once()
    execute.assert_not_awaited()
