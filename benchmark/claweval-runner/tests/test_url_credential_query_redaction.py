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

"""Regression tests for masking credential query/fragment parameters."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

RUNNER_ROOT = Path(__file__).resolve().parent.parent
RUNNER_SRC = RUNNER_ROOT / "src"
SCRIPTS = RUNNER_ROOT / "scripts"
if str(RUNNER_SRC) not in sys.path:
    sys.path.insert(0, str(RUNNER_SRC))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def _load_script(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://api.example.org/v1?api-key=secret", "https://api.example.org/v1?api-key=***"),
        (
            "https://api.example.org/v1?api_key=secret&api-version=1",
            "https://api.example.org/v1?api_key=***&api-version=1",
        ),
        ("https://generativelanguage.example/v1?key=secret", "https://generativelanguage.example/v1?key=***"),
        (
            "https://api.example.org/v1?token=secret#sig=signature",
            "https://api.example.org/v1?token=***#sig=***",
        ),
        (
            "https://user:pw@api.example.org/v1?access_token=secret",
            "https://***@api.example.org/v1?access_token=***",
        ),
        (
            "https://api.example.org/v1?api%5Fkey=secret&empty=&flag",
            "https://api.example.org/v1?api%5Fkey=***&empty=&flag",
        ),
        (
            "https://api.example.org/v1?to%6ben=secret;region=west",
            "https://api.example.org/v1?to%6ben=***;region=west",
        ),
        (
            "https://api.example.org/v1?X-Amz-Signature=secret&X-Amz-Credential=cred",
            "https://api.example.org/v1?X-Amz-Signature=***&X-Amz-Credential=***",
        ),
        (
            "https://api.example.org/v1?api-version=1&region=west",
            "https://api.example.org/v1?api-version=1&region=west",
        ),
        (
            "https://api.example.org/v1?monkey=7&author=me&design=blue",
            "https://api.example.org/v1?monkey=7&author=me&design=blue",
        ),
        ("https://[::1]:8443/v1?password=secret", "https://[::1]:8443/v1?password=***"),
        ("https://api.example.org/v1?token=", "https://api.example.org/v1?token="),
        ("https://api.example.org/v1#section", "https://api.example.org/v1#section"),
        ("https://[bad?token=secret", "<invalid-url>"),
        (None, "<invalid-url>"),
    ],
)
def test_redact_url_masks_credential_parameters(raw: object, expected: str) -> None:
    from ce_runner.redaction import redact_url

    assert redact_url(raw) == expected


def test_redact_text_masks_embedded_urls_with_query_credentials() -> None:
    from ce_runner.redaction import redact_text

    text = "probe https://api.example.org/v1?api-key=secret&region=west failed"
    assert redact_text(text) == "probe https://api.example.org/v1?api-key=***&region=west failed"


def test_check_api_key_masks_query_credentials_in_header_and_error(monkeypatch, capsys) -> None:
    module = _load_script("redaction_check_api_key_query", "check_api_key.py")
    raw = "https://api.example.org/v1?api-key=query-secret&api-version=1"
    targets = [
        {
            "role": "model",
            "api_key": "sk-1234567890abcd",
            "base_url": raw,
            "model_id": "m1",
        }
    ]

    def fail(_target, **_kwargs):
        return {
            "ok": False,
            "error": f"ConnectionError: POST {raw} with sk-1234567890abcd failed",
            "latency_ms": 1,
            "reply": "",
        }

    monkeypatch.setattr(module, "test_one", fail)
    assert module.run(targets, timeout=5.0, max_tokens=8) == 1
    out = capsys.readouterr().out
    assert "https://api.example.org/v1?api-key=***&api-version=1" in out
    assert "query-secret" not in out
    assert "sk-1234567890abcd" not in out
    assert "sk-1...abcd" in out
    assert module._redact_url(raw) == "https://api.example.org/v1?api-key=***&api-version=1"


def test_check_judge_multimodal_masks_query_credentials(monkeypatch, capsys) -> None:
    module = _load_script("redaction_check_judge_query", "check_judge_multimodal.py")
    raw = "https://judge.example/v1?api-key=judge-secret"

    monkeypatch.setattr(module, "check_multimodal", lambda *args, **kwargs: True)
    with pytest.raises(SystemExit) as raised:
        module.main(["--model", "vl", "--api-key", "k", "--base-url", raw])
    assert raised.value.code == 0
    out = capsys.readouterr().out
    assert "Base URL:    https://judge.example/v1?api-key=***" in out
    assert "judge-secret" not in out

    def fail(model, base_url, api_key, *args, **kwargs):
        raise RuntimeError(f"probe failed for {base_url}")

    monkeypatch.setattr(module, "check_multimodal", fail)
    with pytest.raises(SystemExit) as raised:
        module.main(["--model", "vl", "--api-key", "k", "--base-url", raw])
    assert raised.value.code == 1
    out = capsys.readouterr().out
    assert "probe failed for https://judge.example/v1?api-key=***" in out
    assert "judge-secret" not in out
def test_probes_mask_credentials_in_actual_request_url_errors(monkeypatch, capsys) -> None:
    """SDK errors quoting a request URL that differs from the configured base URL stay masked."""
    seen: list[str] = []
    request_url = "https://api.example.org/v1/chat/completions?api-key=query-secret&api-version=1"
    configured = "https://api.example.org/v1?api-key=query-secret&api-version=1"

    class FailingCompletions:
        def create(self, **_kwargs):
            raise RuntimeError(f"Error code: 400 - bad request to {request_url}")

    class FakeOpenAI:
        def __init__(self, api_key=None, base_url=None, timeout=None):
            seen.append(base_url)
            self.chat = SimpleNamespace(completions=FailingCompletions())

    fake = ModuleType("openai")
    fake.OpenAI = FakeOpenAI
    monkeypatch.setitem(sys.modules, "openai", fake)

    api_key = _load_script("redaction_sdk_api_key", "check_api_key.py")
    targets = [
        {
            "role": "model",
            "api_key": "sk-1234567890abcd",
            "base_url": configured,
            "model_id": "m1",
        }
    ]
    assert api_key.run(targets, timeout=5.0, max_tokens=8) == 1
    out = capsys.readouterr().out
    assert "https://api.example.org/v1/chat/completions?api-key=***&api-version=1" in out
    assert "query-secret" not in out

    judge = _load_script("redaction_sdk_judge", "check_judge_multimodal.py")
    with pytest.raises(SystemExit) as raised:
        judge.main(["--model", "vl", "--api-key", "k", "--base-url", configured])
    assert raised.value.code == 1
    out = capsys.readouterr().out
    assert "https://api.example.org/v1/chat/completions?api-key=***&api-version=1" in out
    assert "query-secret" not in out
    assert seen == [configured, configured]
