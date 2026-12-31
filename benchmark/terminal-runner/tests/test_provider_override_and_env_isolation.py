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

"""Regression tests for provider API-key overrides, models.json sync, and env scrubbing."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest


def _write_json(path: Path, payload: dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload)
    path.write_text(raw, encoding="utf-8")
    return raw


@pytest.mark.parametrize(
    "host_api_key",
    ["", None, "sk-host-stale"],
    ids=["empty-key", "missing-key", "stale-key"],
)
def test_api_key_only_override_restores_or_updates_host_provider_with_base_url(
    runner: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_api_key: str | None,
) -> None:
    monkeypatch.delenv("DASHSCOPE_BASE_URL", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)

    host_provider: dict[str, Any] = {
        "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "headers": {"X-Workspace": "keep"},
        "models": [
            {"id": "qwen-max", "name": "Qwen Max", "api": "openai-completions"},
            {"id": None},
        ],
    }
    if host_api_key is not None:
        host_provider["apiKey"] = host_api_key

    host_cfg_path = tmp_path / ".openclaw" / "openclaw.json"
    host_cfg_raw = _write_json(
        host_cfg_path,
        {
            "models": {
                "providers": {
                    "dashscope": host_provider,
                    "unused": {"baseUrl": "https://unused.invalid", "apiKey": ""},
                }
            }
        },
    )

    host_models_path = tmp_path / ".openclaw" / "agents" / "main" / "agent" / "models.json"
    host_models_raw = _write_json(
        host_models_path,
        {
            "providers": {
                "dashscope": {
                    "baseUrl": "https://stale-cache.invalid/v1",
                    "apiKey": "sk-cached-old",
                    "models": [{"id": "qwen-old", "name": "Old"}],
                },
                "other": {"baseUrl": "https://other.invalid/v1", "apiKey": "sk-other"},
            }
        },
    )

    agent = runner.OpenClawExternalAgent(
        model_name="dashscope/qwen3.6-plus",
        extra_env={"DASHSCOPE_API_KEY": "sk-trial"},
    )
    agent._profile_name = "api-key-only"
    agent._run_openclaw = AsyncMock(return_value=(1, "", "fixture stop"))

    result = asyncio.run(agent._run_agent_loop("task", object()))
    profile_dir = Path(result["openclaw_profile_dir"])
    trial_cfg = json.loads((profile_dir / "openclaw.json").read_text(encoding="utf-8"))
    trial_models = json.loads(
        (profile_dir / "agents" / "main" / "agent" / "models.json").read_text(encoding="utf-8")
    )

    expected_provider = {
        "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "apiKey": "sk-trial",
        "headers": {"X-Workspace": "keep"},
        "models": [
            {"id": "qwen-max", "name": "Qwen Max", "api": "openai-completions"},
            {"id": "qwen3.6-plus", "name": "qwen3.6-plus", "api": "openai-completions"},
        ],
    }
    assert trial_cfg["models"]["providers"] == {"dashscope": expected_provider}
    assert trial_models["providers"]["dashscope"] == expected_provider
    assert trial_models["providers"]["other"] == {
        "baseUrl": "https://other.invalid/v1",
        "apiKey": "sk-other",
    }
    assert host_cfg_path.read_text(encoding="utf-8") == host_cfg_raw
    assert host_models_path.read_text(encoding="utf-8") == host_models_raw


def test_api_key_only_override_preserves_declared_model_metadata(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DASHSCOPE_BASE_URL", raising=False)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-env-trial")

    declared = {
        "id": "qwen3.6-plus",
        "name": "Qwen 3.6 Plus",
        "api": "anthropic-messages",
        "maxTokens": 8192,
    }
    _write_json(
        tmp_path / ".openclaw" / "openclaw.json",
        {
            "models": {
                "providers": {
                    "dashscope": {
                        "baseUrl": "https://dashscope.aliyuncs.com/apps/anthropic",
                        "apiKey": "",
                        "models": [declared],
                    }
                }
            }
        },
    )

    agent = runner.OpenClawExternalAgent(model_name="dashscope/qwen3.6-plus")
    agent._profile_name = "api-key-declared"
    agent._run_openclaw = AsyncMock(return_value=(1, "", "fixture stop"))

    result = asyncio.run(agent._run_agent_loop("task", object()))
    trial_cfg = json.loads(
        (Path(result["openclaw_profile_dir"]) / "openclaw.json").read_text(encoding="utf-8")
    )
    assert trial_cfg["models"]["providers"] == {
        "dashscope": {
            "baseUrl": "https://dashscope.aliyuncs.com/apps/anthropic",
            "apiKey": "sk-env-trial",
            "models": [declared],
        }
    }


def test_base_url_and_api_key_override_overwrites_stale_host_models_json(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    host_models_path = tmp_path / ".openclaw" / "agents" / "main" / "agent" / "models.json"
    host_models_raw = _write_json(
        host_models_path,
        {
            "providers": {
                "openai": {
                    "baseUrl": "https://stale-openai.invalid/v1",
                    "apiKey": "sk-old",
                    "models": [{"id": "gpt-4o", "name": "GPT-4o"}],
                },
                "codex": {"apiKey": "codex-app-server"},
                "keep": {"baseUrl": "https://keep.invalid/v1", "apiKey": "sk-keep"},
            }
        },
    )

    agent = runner.OpenClawExternalAgent(
        model_name="openai/qwen3.6-plus",
        extra_env={
            "OPENAI_BASE_URL": "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "OPENAI_API_KEY": "sk-trial",
        },
    )
    agent._profile_name = "sync-models"
    agent._run_openclaw = AsyncMock(return_value=(1, "", "fixture stop"))

    result = asyncio.run(agent._run_agent_loop("task", object()))
    profile_dir = Path(result["openclaw_profile_dir"])
    trial_cfg = json.loads((profile_dir / "openclaw.json").read_text(encoding="utf-8"))
    trial_models = json.loads(
        (profile_dir / "agents" / "main" / "agent" / "models.json").read_text(encoding="utf-8")
    )

    expected_openai = {
        "baseUrl": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "apiKey": "sk-trial",
        "models": [
            {"id": "qwen3.6-plus", "name": "qwen3.6-plus", "api": "openai-completions"}
        ],
    }
    assert trial_cfg["models"]["providers"]["openai"] == expected_openai
    assert trial_models["providers"] == {
        "keep": {"baseUrl": "https://keep.invalid/v1", "apiKey": "sk-keep"},
        "openai": expected_openai,
    }
    assert host_models_path.read_text(encoding="utf-8") == host_models_raw


def test_api_key_only_bundled_provider_evicts_stale_models_json_without_synthesizing_config(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    _write_json(
        tmp_path / ".openclaw" / "openclaw.json",
        {
            "models": {
                "providers": {
                    "other": {"baseUrl": "https://other.invalid/v1", "apiKey": "sk-other"}
                }
            }
        },
    )
    host_models_path = tmp_path / ".openclaw" / "agents" / "main" / "agent" / "models.json"
    host_models_raw = _write_json(
        host_models_path,
        {
            "providers": {
                "openai": {
                    "baseUrl": "https://stale-openai.invalid/v1",
                    "apiKey": "sk-stale",
                    "models": [{"id": "gpt-4o", "name": "GPT-4o"}],
                },
                "other": {"baseUrl": "https://other.invalid/v1", "apiKey": "sk-other"},
            }
        },
    )

    agent = runner.OpenClawExternalAgent(
        model_name="openai/gpt-4o",
        extra_env={"OPENAI_API_KEY": "sk-trial"},
    )
    agent._profile_name = "bundled-evict"
    invoke = AsyncMock(return_value=(1, "", "fixture stop"))
    agent._run_openclaw = invoke

    result = asyncio.run(agent._run_agent_loop("task", object()))
    profile_dir = Path(result["openclaw_profile_dir"])
    trial_cfg = json.loads((profile_dir / "openclaw.json").read_text(encoding="utf-8"))
    trial_models = json.loads(
        (profile_dir / "agents" / "main" / "agent" / "models.json").read_text(encoding="utf-8")
    )

    assert "openai" not in trial_cfg["models"]["providers"]
    assert trial_cfg["models"]["providers"] == {
        "other": {"baseUrl": "https://other.invalid/v1", "apiKey": "sk-other"}
    }
    assert trial_models["providers"] == {
        "other": {"baseUrl": "https://other.invalid/v1", "apiKey": "sk-other"}
    }
    assert invoke.await_args is not None
    assert invoke.await_args.args[1]["OPENAI_API_KEY"] == "sk-trial"
    assert host_models_path.read_text(encoding="utf-8") == host_models_raw


@pytest.mark.parametrize("bad_base_url", [None, "", "   "], ids=["missing", "empty", "blank"])
def test_api_key_only_override_evicts_base_url_less_stale_host_provider(
    runner: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_base_url: str | None,
) -> None:
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    host_openai: dict[str, Any] = {"apiKey": "sk-host-stale"}
    if bad_base_url is not None:
        host_openai["baseUrl"] = bad_base_url
    _write_json(
        tmp_path / ".openclaw" / "openclaw.json",
        {"models": {"providers": {"openai": host_openai}}},
    )
    _write_json(
        tmp_path / ".openclaw" / "agents" / "main" / "agent" / "models.json",
        {"providers": {"openai": {"apiKey": "sk-cached-stale"}}},
    )

    agent = runner.OpenClawExternalAgent(
        model_name="openai/gpt-4o",
        extra_env={"OPENAI_API_KEY": "sk-trial"},
    )
    agent._profile_name = "no-baseurl-stale"
    agent._run_openclaw = AsyncMock(return_value=(1, "", "fixture stop"))

    result = asyncio.run(agent._run_agent_loop("task", object()))
    profile_dir = Path(result["openclaw_profile_dir"])
    trial_cfg = json.loads((profile_dir / "openclaw.json").read_text(encoding="utf-8"))
    trial_models = json.loads(
        (profile_dir / "agents" / "main" / "agent" / "models.json").read_text(encoding="utf-8")
    )

    assert "openai" not in trial_cfg["models"]["providers"]
    assert "openai" not in trial_models["providers"]


@pytest.mark.parametrize(
    "pin_keys",
    [
        ("OPENCLAW_STATE_DIR",),
        ("OPENCLAW_CONFIG_PATH",),
        ("OPENCLAW_STATE_DIR", "OPENCLAW_CONFIG_PATH"),
    ],
    ids=["state-dir-only", "config-path-only", "both-pinned"],
)
def test_sync_run_openclaw_scrubs_inherited_openclaw_home_and_config_when_pinned(
    runner: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pin_keys: tuple[str, ...],
) -> None:
    host_home = str(tmp_path / "host-openclaw-home")
    host_cfg = str(tmp_path / "host-legacy-config.json")
    monkeypatch.setenv("OPENCLAW_HOME", host_home)
    monkeypatch.setenv("OPENCLAW_CONFIG", host_cfg)

    probe = [
        sys.executable,
        "-c",
        (
            "import json, os; print(json.dumps({k: os.getenv(k) for k in "
            "('OPENCLAW_STATE_DIR', 'OPENCLAW_CONFIG_PATH', 'OPENCLAW_HOME', 'OPENCLAW_CONFIG')}))"
        ),
    ]
    pinned: dict[str, str] = {}
    if "OPENCLAW_STATE_DIR" in pin_keys:
        pinned["OPENCLAW_STATE_DIR"] = str(tmp_path / "trial-state")
    if "OPENCLAW_CONFIG_PATH" in pin_keys:
        pinned["OPENCLAW_CONFIG_PATH"] = str(tmp_path / "trial-state" / "openclaw.json")

    rc, stdout, stderr = runner.OpenClawExternalAgent._sync_run_openclaw(probe, pinned)
    assert rc == 0, stderr
    seen = json.loads(stdout)
    for key, expected in pinned.items():
        assert seen[key] == expected
    assert seen["OPENCLAW_HOME"] is None
    assert seen["OPENCLAW_CONFIG"] is None

    # Explicit extra_env entries must still be honored while unmentioned inherited keys stay scrubbed.
    explicit_home = str(tmp_path / "explicit-home")
    rc2, stdout2, stderr2 = runner.OpenClawExternalAgent._sync_run_openclaw(
        probe, {**pinned, "OPENCLAW_HOME": explicit_home}
    )
    assert rc2 == 0, stderr2
    seen2 = json.loads(stdout2)
    assert seen2["OPENCLAW_HOME"] == explicit_home
    assert seen2["OPENCLAW_CONFIG"] is None

    # Parent environment must never be mutated.
    assert os.environ["OPENCLAW_HOME"] == host_home
    assert os.environ["OPENCLAW_CONFIG"] == host_cfg


@pytest.mark.skipif(os.name != "posix", reason="requires an executable CLI stub")
def test_trial_loop_scrubs_inherited_openclaw_home_and_config_on_subprocess_and_retry(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCLAW_HOME", str(tmp_path / "host-home"))
    monkeypatch.setenv("OPENCLAW_CONFIG", str(tmp_path / "host-legacy.json"))
    monkeypatch.setenv("OPENCLAW_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("OPENCLAW_CONFIG_PATH", str(tmp_path / "host-openclaw.json"))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("OPENCLAW_NO_OUTPUT_TIMEOUT", "10")

    cli = tmp_path / "openclaw"
    cli.write_text(
        f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

log = Path(__file__).with_name("env_calls.jsonl")
first = not log.exists()
keys = (
    "OPENCLAW_STATE_DIR",
    "OPENCLAW_CONFIG_PATH",
    "OPENCLAW_HOME",
    "OPENCLAW_CONFIG",
    "OPENAI_API_KEY",
)
with log.open("a", encoding="utf-8") as out:
    print(json.dumps({{k: os.getenv(k) for k in keys}}), file=out)
if first:
    print("no stdout for 1s (likely API hang)", file=sys.stderr)
    sys.exit(1)
print('{{"meta":{{"aborted":true}}}}')
""",
        encoding="utf-8",
    )
    cli.chmod(0o700)

    agent = runner.OpenClawExternalAgent(
        model_name="openai/gpt-4o",
        extra_env={"OPENAI_API_KEY": "sk-trial"},
    )
    agent._profile_name = "scrub-retry"
    result = asyncio.run(agent._run_agent_loop("task", object()))
    profile = Path(result["openclaw_profile_dir"])

    calls = [
        json.loads(line)
        for line in (tmp_path / "env_calls.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    expected = {
        "OPENCLAW_STATE_DIR": str(profile),
        "OPENCLAW_CONFIG_PATH": str(profile / "openclaw.json"),
        "OPENCLAW_HOME": None,
        "OPENCLAW_CONFIG": None,
        "OPENAI_API_KEY": "sk-trial",
    }
    assert calls == [expected, expected]
    assert os.environ["OPENCLAW_HOME"] == str(tmp_path / "host-home")
    assert os.environ["OPENCLAW_CONFIG"] == str(tmp_path / "host-legacy.json")


@pytest.mark.parametrize("override_url", [False, True])
@pytest.mark.parametrize("host_key", ["", "fixture"])
def test_new_model_inherits_provider_api(
    runner: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    override_url: bool, host_key: str,
) -> None:
    monkeypatch.delenv("CUSTOM_BASE_URL", raising=False)
    provider = {
        "api": "anthropic-messages",
        "baseUrl": "https://host.invalid",
        "apiKey": host_key,
        "models": [{"id": "existing", "api": "openai-responses"}],
    }
    host = tmp_path / ".openclaw" / "openclaw.json"
    original = _write_json(host, {"models": {"providers": {"custom": provider}}})
    cache = Path("agents/main/agent/models.json")
    _write_json(host.parent / cache, {"providers": {}})
    env = {"CUSTOM_API_KEY": "trial"}
    if override_url:
        env["CUSTOM_BASE_URL"] = "https://trial.invalid"
    agent = runner.OpenClawExternalAgent(model_name="custom/new", extra_env=env)
    agent._profile_name = "protocol"
    agent._run_openclaw = AsyncMock(return_value=(1, "", "fixture stop"))
    result = asyncio.run(agent._run_agent_loop("task", object()))
    trial = Path(result["openclaw_profile_dir"])
    config = json.loads((trial / "openclaw.json").read_text(encoding="utf-8"))
    synced = json.loads((trial / cache).read_text(encoding="utf-8"))
    actual = config["models"]["providers"]["custom"]
    assert actual["models"] == [
        *provider["models"], {"id": "new", "name": "new", "api": "anthropic-messages"}
    ]
    assert synced["providers"]["custom"] == actual
    assert host.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("host_key", [None, ""], ids=["missing-key", "empty-key"])
def test_existing_model_retains_provider_api_when_trial_overrides_credentials(
    runner: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_key: str | None,
) -> None:
    monkeypatch.delenv("CUSTOM_BASE_URL", raising=False)
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
    provider: dict[str, Any] = {
        "api": "anthropic-messages",
        "baseUrl": "https://host.invalid",
        "headers": {"X-Host-Only": "fixture"},
        "models": [{"id": "trial", "name": "Trial", "maxTokens": 4096}],
    }
    if host_key is not None:
        provider["apiKey"] = host_key
    host = tmp_path / ".openclaw" / "openclaw.json"
    original = _write_json(host, {"models": {"providers": {"custom": provider}}})
    cache = Path("agents/main/agent/models.json")
    _write_json(host.parent / cache, {"providers": {}})

    agent = runner.OpenClawExternalAgent(
        model_name="custom/trial",
        extra_env={
            "CUSTOM_BASE_URL": "https://trial.invalid",
            "CUSTOM_API_KEY": "fixture",
        },
    )
    agent._profile_name = "existing-model-protocol"
    agent._run_openclaw = AsyncMock(return_value=(1, "", "fixture stop"))

    result = asyncio.run(agent._run_agent_loop("task", object()))
    trial = Path(result["openclaw_profile_dir"])
    config = json.loads((trial / "openclaw.json").read_text(encoding="utf-8"))
    synced = json.loads((trial / cache).read_text(encoding="utf-8"))

    expected = {
        "api": "anthropic-messages",
        "baseUrl": "https://trial.invalid",
        "apiKey": "fixture",
        "models": [{"id": "trial", "name": "Trial", "maxTokens": 4096}],
    }
    assert config["models"]["providers"]["custom"] == expected
    assert synced["providers"]["custom"] == expected
    assert host.read_text(encoding="utf-8") == original
