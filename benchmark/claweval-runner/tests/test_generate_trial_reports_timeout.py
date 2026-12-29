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

"""Unit tests for OpenAI client timeout in scripts/generate_trial_reports.py."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import patch

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "generate_trial_reports.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("generate_trial_reports_timeout_mod", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_get_llm_client_passes_default_and_custom_timeout() -> None:
    mod = _load_mod()
    calls: list[dict[str, object]] = []

    class FakeOpenAI:
        def __init__(self, **kwargs):
            calls.append(kwargs)

    fake_openai = types.ModuleType("openai")
    fake_openai.OpenAI = FakeOpenAI  # type: ignore[attr-defined]
    with patch.dict(sys.modules, {"openai": fake_openai}):
        mod.get_llm_client("sk-test", "https://api.example.com/v1")
        mod.get_llm_client("sk-test", "https://api.example.com/v1", timeout=15.0)

    assert calls[0]["timeout"] == mod._LLM_TIMEOUT
    assert calls[1]["timeout"] == 15.0
