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


def test_trial_agent_selection_matches_cli_models_and_usage(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCLAW_THINKING", "off")
    models = tmp_path / ".openclaw/agents/research/agent/models.json"
    models.parent.mkdir(parents=True)
    models.write_text('{"providers": {}}', encoding="utf-8")
    agent = runner.OpenClawExternalAgent(
        extra_env={"OPENCLAW_AGENT_ID": "Research", "OPENCLAW_THINKING": "high"}
    )
    agent._profile_name = "selection"
    profile = tmp_path / ".openclaw-selection/agents/research"

    def invoke(cmd: list[str], extra_env: dict[str, str], cancelled: Any) -> tuple[int, str, str]:
        assert cmd[cmd.index("--agent") + 1] == "research"
        assert cmd[cmd.index("--thinking") + 1] == "high"
        assert (profile / "agent/models.json").is_file()
        sessions = profile / "sessions"
        sessions.mkdir()
        usage = {"input": 4, "output": 3, "totalTokens": 7}
        event = {"type": "message", "message": {"role": "assistant", "usage": usage}}
        (sessions / "run.jsonl").write_text(json.dumps(event), encoding="utf-8")
        return 1, '{"meta":{"agentMeta":{"sessionId":"run"}}}', "fixture end"

    monkeypatch.setattr(agent, "_sync_run_openclaw", invoke)
    result = asyncio.run(agent._run_agent_loop("task", object()))
    assert result["session_tokens"]["total_tokens"] == 7


def test_trial_agent_selection_rejects_invalid_id_before_setup(runner: Any, tmp_path: Path) -> None:
    agent = runner.OpenClawExternalAgent(extra_env={"OPENCLAW_AGENT_ID": "two/parts"})
    agent._profile_name = "invalid"
    agent._run_openclaw = AsyncMock(return_value=(1, "", "fixture end"))
    with pytest.raises(ValueError, match="OPENCLAW_AGENT_ID"):
        asyncio.run(agent._run_agent_loop("task", object()))
    assert not (tmp_path / ".openclaw-invalid").exists()


@pytest.mark.parametrize("bad_id", [[], {"value": "old"}, None, "  "])
def test_trial_provider_skips_invalid_model_ids(runner: Any, tmp_path: Path, bad_id: Any) -> None:
    host = tmp_path / ".openclaw" / "openclaw.json"
    host.parent.mkdir()
    keep = {"id": "working", "name": "Working"}
    provider = {"apiKey": "fixture", "models": [keep, {"id": bad_id}, None]}
    original = json.dumps({"models": {"providers": {"custom": provider}}})
    host.write_text(original, encoding="utf-8")
    agent = runner.OpenClawExternalAgent(
        model_name="custom/trial", extra_env={"CUSTOM_BASE_URL": "https://example.invalid"}
    )
    agent._profile_name = "trial"
    agent._run_openclaw = AsyncMock(return_value=(1, "", "fixture stopped after setup"))
    result = asyncio.run(agent._run_agent_loop("task", object()))
    profile = Path(result["openclaw_profile_dir"]) / "openclaw.json"
    providers = json.loads(profile.read_text(encoding="utf-8"))["models"]["providers"]
    assert providers["custom"]["models"] == [
        keep, {"id": "trial", "name": "trial", "api": "openai-completions"},
    ]
    assert host.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("host_key", [None, "", "host-key"])
def test_env_configured_provider_retains_declared_model_protocol(
    runner: Any, tmp_path: Path, host_key: str | None
) -> None:
    host = tmp_path / ".openclaw" / "openclaw.json"
    host.parent.mkdir()
    model = {"id": "trial", "name": "Trial", "api": "anthropic-messages", "maxTokens": 4096}
    provider: dict[str, Any] = {"models": [model], "baseUrl": "https://host.invalid"}
    if host_key is not None:
        provider["apiKey"] = host_key
    if not host_key:
        provider["headers"] = {"X-Host-Only": "fixture"}
    providers = {"custom": provider, "unused": {"models": [model]}}
    original = json.dumps({"models": {"providers": providers}})
    host.write_text(original, encoding="utf-8")
    agent = runner.OpenClawExternalAgent(
        model_name="custom/trial",
        extra_env={"CUSTOM_BASE_URL": "https://trial.invalid", "CUSTOM_API_KEY": "fixture"},
    )
    agent._profile_name = "provider"
    agent._run_openclaw = AsyncMock(return_value=(1, "", "fixture stopped after setup"))
    result = asyncio.run(agent._run_agent_loop("task", object()))
    profile = Path(result["openclaw_profile_dir"]) / "openclaw.json"
    actual = json.loads(profile.read_text(encoding="utf-8"))["models"]["providers"]
    assert actual == {
        "custom": {"baseUrl": "https://trial.invalid", "apiKey": "fixture", "models": [model]}
    }
    assert host.read_text(encoding="utf-8") == original
