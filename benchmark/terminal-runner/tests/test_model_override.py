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

"""Exercise model overrides through the public external-agent run method."""

import asyncio
import importlib.util
import json
import logging
import sys
import types
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("host_model", "override", "expected"),
    [
        ("openai/original", "openai/requested", {"primary": "openai/requested"}),
        (
            {"primary": "openai/original", "fallbacks": ["openai/backup"]},
            "openai/requested",
            {"primary": "openai/requested", "fallbacks": ["openai/backup"]},
        ),
        (None, "openai/requested", {"primary": "openai/requested"}),
        ("openai/original", None, "openai/original"),
    ],
)
def test_external_run_preserves_model_config(
    tmp_path, monkeypatch, host_model, override, expected
):
    class BaseAgent:
        def __init__(self):
            self.model_name = override
            self.logger = logging.getLogger("model-config-test")

    for name, symbol, value in (
        ("harbor.agents.base", "BaseAgent", BaseAgent),
        ("harbor.environments.base", "BaseEnvironment", object),
        ("harbor.models.agent.context", "AgentContext", object),
    ):
        stub = types.ModuleType(name)
        setattr(stub, symbol, value)
        monkeypatch.setitem(sys.modules, name, stub)

    path = Path(__file__).parents[1] / "external_agent" / "openclaw_external_agent.py"
    spec = importlib.util.spec_from_file_location("model_config_adapter", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "3")
    config_dir = tmp_path / ".openclaw"
    config_dir.mkdir()
    defaults = {"models": {"openai/original": {"alias": "old"}}}
    if host_model is not None:
        defaults["model"] = host_model
    config = {"agents": {"defaults": defaults}}
    host_file = config_dir / "openclaw.json"
    host_file.write_text(json.dumps(config), encoding="utf-8")
    original = host_file.read_bytes()

    agent = module.OpenClawExternalAgent()
    agent._profile_name = "fixture"
    agent._harbor_container_id = "container"
    calls = []

    def reply(cmd, extra_env=None):
        calls.append(cmd)
        payload = {
            "meta": {"agentMeta": {"sessionId": "session"}},
            "payloads": [
                {
                    "text": "```bash\nprintf done\n```"
                    if len(calls) == 1
                    else "TASK_COMPLETE"
                }
            ],
        }
        return 0, json.dumps(payload), ""

    async def execute(environment, command):
        return types.SimpleNamespace(exit_code=0, stdout="done", stderr="")

    monkeypatch.setattr(agent, "_sync_run_openclaw", reply)
    monkeypatch.setattr(agent, "_env_exec", execute)
    context = types.SimpleNamespace()
    asyncio.run(agent.run("complete the task", object(), context))
    assert context.metadata["exit_code"] == 0
    assert len(calls) == 2
    profile = json.loads(
        (tmp_path / ".openclaw-fixture" / "openclaw.json").read_text(encoding="utf-8")
    )
    assert profile["agents"]["defaults"]["model"] == expected
    assert profile["agents"]["defaults"]["models"]["openai/original"] == {
        "alias": "old"
    }
    if override:
        assert override in profile["agents"]["defaults"]["models"]
        assert calls[0][calls[0].index("--model") + 1] == override
    else:
        assert "--model" not in calls[0]
    assert host_file.read_bytes() == original
