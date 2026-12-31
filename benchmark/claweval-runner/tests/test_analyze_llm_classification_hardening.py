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

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


def _load_analyze(monkeypatch: pytest.MonkeyPatch):
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("analyze_llm_hardening", scripts / "analyze.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _response(content=None, *, choices_present: bool = True):
    if not choices_present:
        return SimpleNamespace(choices=[])
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def _call(mod, response=None, error: Exception | None = None, api_key: str = "sk-live-supersecret-987654"):
    captured = {}

    class FakeCompletions:
        def create(self, **kwargs):
            captured["create"] = kwargs
            if error is not None:
                raise error
            return response

    class FakeClient:
        def __init__(self, *args, **kwargs):
            captured["init"] = kwargs
            self.chat = SimpleNamespace(completions=FakeCompletions())

    with patch.object(mod, "OpenAI", side_effect=FakeClient):
        result = mod.llm_classify_failure(
            {"task_id": "T001"},
            {"task_score": 0, "scores": {}, "passed": False},
            {},
            api_key,
            "https://judge.example/v1",
            "judge-model",
        )
    return result, captured


def test_llm_client_uses_timeout_and_parses_structured_content(monkeypatch):
    mod = _load_analyze(monkeypatch)
    payload = '{"category":"tool_loop","key_reason_zh":"反复调用失败工具"}'
    response = _response([{"type": "text", "text": payload}])

    result, captured = _call(mod, response=response)

    assert result == {"category": "tool_loop", "key_reason_zh": "反复调用失败工具"}
    assert captured["init"]["timeout"] == mod._LLM_TIMEOUT
    assert captured["init"]["timeout"] > 0
    assert captured["create"]["model"] == "judge-model"


def test_llm_empty_choices_returns_fallback(monkeypatch):
    mod = _load_analyze(monkeypatch)

    result, _ = _call(mod, response=_response(choices_present=False))

    assert result["category"] == "other"
    assert result["key_reason_zh"].startswith("LLM error:")
    assert "empty choices" in result["key_reason_zh"]


@pytest.mark.parametrize("content", [None, [{"type": "text"}], [{"type": "image"}]])
def test_llm_missing_content_returns_fallback(monkeypatch, content):
    mod = _load_analyze(monkeypatch)

    result, _ = _call(mod, response=_response(content))

    assert result["category"] == "other"
    assert result["key_reason_zh"].startswith("LLM error:")


def test_llm_redacts_api_key_from_error(monkeypatch):
    mod = _load_analyze(monkeypatch)
    secret = "sk-live-supersecret-987654"

    result, _ = _call(mod, error=RuntimeError(f"401 invalid api key {secret}"), api_key=secret)

    assert result["category"] == "other"
    assert secret not in result["key_reason_zh"]
    assert "sk-live-supersecret" not in result["key_reason_zh"]
    assert "***" in result["key_reason_zh"]


def test_llm_redacts_url_credentials_from_error(monkeypatch):
    mod = _load_analyze(monkeypatch)

    result, _ = _call(
        mod,
        error=RuntimeError(
            "401 for https://alice:topsecretpass@judge.example/v1/chat/completions invalid key "
            "sk-live-supersecret-987654"
        ),
    )

    reason = result["key_reason_zh"]
    assert result["category"] == "other"
    assert "alice" not in reason
    assert "topsecretpass" not in reason
    assert "sk-live-supersecret" not in reason
    assert "https://***@judge.example/v1/chat/completions" in reason
