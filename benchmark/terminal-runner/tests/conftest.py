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

"""Isolated host profile and OpenClaw adapter for Harbor trial tests."""

import importlib.util
import logging
import sys
import types
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    class BaseAgent:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.model_name = kwargs.get("model_name")
            self.logger = logging.getLogger("fixture-agent")

    names = (
        "harbor",
        "harbor.agents",
        "harbor.agents.base",
        "harbor.environments",
        "harbor.environments.base",
        "harbor.models",
        "harbor.models.agent",
        "harbor.models.agent.context",
    )
    for name in names:
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["harbor.agents.base"].BaseAgent = BaseAgent
    sys.modules["harbor.environments.base"].BaseEnvironment = object
    sys.modules["harbor.models.agent.context"].AgentContext = object
    path = Path(__file__).parents[1] / "external_agent" / "openclaw_external_agent.py"
    spec = importlib.util.spec_from_file_location("fixture_openclaw", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OPENCLAW_NO_OUTPUT_TIMEOUT", "1")
    monkeypatch.setenv("OPENCLAW_TIMEOUT", "6")
    monkeypatch.setenv("OPENCLAW_MAX_ITERATIONS", "3")
    monkeypatch.setenv("OPENCLAW_AGENT_ID", "main")
    monkeypatch.setenv("OPENCLAW_MAX_STDOUT_BYTES", "102400")
    return module
