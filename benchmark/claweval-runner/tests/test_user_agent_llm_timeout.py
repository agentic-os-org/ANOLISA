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

"""Regression tests for UserAgent LLM timeout bounding and empty-choice handling."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import agent

_UA_CONFIG = {
    "model_id": "ua-model",
    "api_key": "ua-key",
    "base_url": "http://127.0.0.1:9999/v1",
}


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> None:
    agent._clear_agent_error()
    monkeypatch.delenv("CE_RUNNER_USER_AGENT_LLM_TIMEOUT_S", raising=False)
    yield
    agent._clear_agent_error()


def _make_fake_openai(
    create_mock: MagicMock,
    captured_init: list[dict[str, object]],
) -> types.ModuleType:
    class FakeOpenAI:
        def __init__(self, **kwargs: object) -> None:
            captured_init.append(dict(kwargs))
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=create_mock)
            )

    mod = types.ModuleType("openai")
    mod.OpenAI = FakeOpenAI  # type: ignore[attr-defined]
    return mod


def _valid_response(text: str = "Sounds good.") -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content=text),
            )
        ]
    )


def _write_task(tmp_path: Path) -> Path:
    task = tmp_path / "task.yaml"
    task.write_text(
        "task_id: C01\n"
        "prompt: Ask for a date\n"
        "user_agent:\n"
        "  enabled: true\n"
        "  persona: p\n"
        "  max_rounds: 3\n",
        encoding="utf-8",
    )
    return task


def _write_transcript(tmp_path: Path) -> Path:
    transcript = tmp_path / "first.jsonl"
    transcript.write_text(
        '{"type":"message","message":{"role":"assistant",'
        '"content":"Which day?"}}\n',
        encoding="utf-8",
    )
    return transcript


def test_default_timeout_and_zero_sdk_retries() -> None:
    assert agent.DEFAULT_USER_AGENT_LLM_TIMEOUT_S == 60.0

    captured: list[dict[str, object]] = []
    create = MagicMock(return_value=_valid_response("Tuesday works."))
    sdk = _make_fake_openai(create, captured)

    with patch.dict(sys.modules, {"openai": sdk}):
        reply = agent._call_user_agent_llm(
            _UA_CONFIG,
            "persona",
            [{"role": "assistant", "text": "Which day?"}],
        )

    assert reply == "Tuesday works."
    assert agent.last_agent_error() == ""
    assert captured == [
        {
            "api_key": "ua-key",
            "base_url": "http://127.0.0.1:9999/v1",
            "timeout": 60.0,
            "max_retries": 0,
        }
    ]
    create.assert_called_once()


@pytest.mark.parametrize(
    ("raw_env", "expected", "warns"),
    [
        ("", 60.0, False),
        ("   ", 60.0, False),
        ("15", 15.0, False),
        (" 12.5 ", 12.5, False),
        ("1000000", 1_000_000.0, False),
        ("0", 60.0, True),
        ("-0.0", 60.0, True),
        ("-5", 60.0, True),
        ("nan", 60.0, True),
        ("inf", 60.0, True),
        ("-inf", 60.0, True),
        ("1e309", 60.0, True),
        ("1e20", 60.0, True),
        ("abc", 60.0, True),
    ],
)
def test_env_timeout_override_and_invalid_fallback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    raw_env: str,
    expected: float,
    warns: bool,
) -> None:
    monkeypatch.setenv("CE_RUNNER_USER_AGENT_LLM_TIMEOUT_S", raw_env)
    captured: list[dict[str, object]] = []
    create = MagicMock(return_value=_valid_response("OK"))
    sdk = _make_fake_openai(create, captured)

    with patch.dict(sys.modules, {"openai": sdk}):
        reply = agent._call_user_agent_llm(_UA_CONFIG, "persona", [])

    assert reply == "OK"
    assert agent.last_agent_error() == ""
    assert len(captured) == 1
    assert captured[0]["timeout"] == expected
    assert captured[0]["max_retries"] == 0
    out = capsys.readouterr().out
    assert ("[WARNING]" in out and "CE_RUNNER_USER_AGENT_LLM_TIMEOUT_S" in out) is warns


def test_explicit_timeout_precedence_over_invalid_env(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CE_RUNNER_USER_AGENT_LLM_TIMEOUT_S", "not-a-number")
    captured: list[dict[str, object]] = []
    create = MagicMock(return_value=_valid_response("Confirmed"))
    sdk = _make_fake_openai(create, captured)

    with patch.dict(sys.modules, {"openai": sdk}):
        reply = agent._call_user_agent_llm(
            _UA_CONFIG, "persona", [], timeout=25
        )

    assert reply == "Confirmed"
    assert agent.last_agent_error() == ""
    assert len(captured) == 1
    assert captured[0]["timeout"] == 25.0
    assert captured[0]["max_retries"] == 0
    assert "CE_RUNNER_USER_AGENT_LLM_TIMEOUT_S" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "bad_timeout",
    [
        0,
        -1,
        -0.5,
        float("nan"),
        float("inf"),
        float("-inf"),
        1e20,
        10**400,
        True,
        False,
        "10",
    ],
)
def test_invalid_explicit_timeout_raises_value_error_before_client_init(
    bad_timeout: object,
) -> None:
    captured: list[dict[str, object]] = []
    create = MagicMock(return_value=_valid_response("OK"))
    sdk = _make_fake_openai(create, captured)

    with (
        patch.dict(sys.modules, {"openai": sdk}),
        patch.object(agent.time, "sleep") as pause,
    ):
        with pytest.raises(ValueError, match="timeout"):
            agent._call_user_agent_llm(
                _UA_CONFIG, "persona", [], timeout=bad_timeout  # type: ignore[arg-type]
            )

    assert captured == []
    create.assert_not_called()
    pause.assert_not_called()


@pytest.mark.parametrize(
    "response",
    [
        SimpleNamespace(choices=[]),
        SimpleNamespace(choices=()),
        SimpleNamespace(choices=None),
        SimpleNamespace(),
        None,
        SimpleNamespace(choices=[None]),
        SimpleNamespace(choices="bad"),
        SimpleNamespace(choices={"unexpected": True}),
    ],
)
def test_empty_or_malformed_choices_returns_none_immediately_without_retry(
    capsys: pytest.CaptureFixture[str],
    response: object,
) -> None:
    captured: list[dict[str, object]] = []
    create = MagicMock(return_value=response)
    sdk = _make_fake_openai(create, captured)

    with (
        patch.dict(sys.modules, {"openai": sdk}),
        patch.object(agent.time, "sleep") as pause,
    ):
        reply = agent._call_user_agent_llm(_UA_CONFIG, "persona", [])

    assert reply is None
    assert agent.last_agent_error() == "user_agent_llm_empty_response"
    assert create.call_count == 1
    pause.assert_not_called()
    assert len(captured) == 1
    assert captured[0]["timeout"] == 60.0
    assert captured[0]["max_retries"] == 0
    assert "[ERROR]" in capsys.readouterr().out


@pytest.mark.parametrize(
    "response",
    [
        SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=None)]),
        SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop")]),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content=None),
                )
            ]
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content="   "),
                )
            ]
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content=["not", "a", "str"]),
                )
            ]
        ),
    ],
)
def test_missing_message_or_non_text_content_returns_none_immediately(
    response: object,
) -> None:
    captured: list[dict[str, object]] = []
    create = MagicMock(return_value=response)
    sdk = _make_fake_openai(create, captured)

    with (
        patch.dict(sys.modules, {"openai": sdk}),
        patch.object(agent.time, "sleep") as pause,
    ):
        reply = agent._call_user_agent_llm(_UA_CONFIG, "persona", [])

    assert reply is None
    assert agent.last_agent_error() == "user_agent_llm_empty_response"
    assert create.call_count == 1
    pause.assert_not_called()
    assert len(captured) == 1
    assert captured[0]["timeout"] == 60.0
    assert captured[0]["max_retries"] == 0


def test_empty_choices_marks_dialogue_as_error_without_retrying(
    tmp_path: Path,
) -> None:
    task = _write_task(tmp_path)
    transcript = _write_transcript(tmp_path)
    captured: list[dict[str, object]] = []
    create = MagicMock(return_value=SimpleNamespace(choices=[]))
    sdk = _make_fake_openai(create, captured)
    progress = agent.DialogueProgress()

    with (
        patch.dict(sys.modules, {"openai": sdk}),
        patch.object(agent, "run_agent", return_value=str(transcript)),
        patch.object(agent.time, "sleep") as pause,
        patch.object(agent, "_run_agent_continue") as continue_run,
    ):
        session = agent.run_agent_with_user_agent(
            "C01-t1", str(task), 10, _UA_CONFIG, progress=progress
        )

    assert not session
    assert agent.last_agent_error() == "user_agent_llm_empty_response"
    assert not progress.done and progress.rounds == 0
    assert create.call_count == 1
    pause.assert_not_called()
    continue_run.assert_not_called()
    assert transcript.is_file()
    assert len(captured) == 1
    assert captured[0]["timeout"] == 60.0
    assert captured[0]["max_retries"] == 0


def test_transient_network_error_still_retries_and_recovers() -> None:
    captured: list[dict[str, object]] = []
    create = MagicMock(
        side_effect=[
            TimeoutError("read timed out"),
            ConnectionError("connection reset"),
            _valid_response("Friday afternoon."),
        ]
    )
    sdk = _make_fake_openai(create, captured)

    with (
        patch.dict(sys.modules, {"openai": sdk}),
        patch.object(agent.time, "sleep") as pause,
    ):
        reply = agent._call_user_agent_llm(_UA_CONFIG, "persona", [])

    assert reply == "Friday afternoon."
    assert agent.last_agent_error() == ""
    assert create.call_count == 3
    assert pause.call_count == 2
    assert len(captured) == 1
    assert captured[0]["timeout"] == 60.0
    assert captured[0]["max_retries"] == 0


def test_exhausted_transient_retries_records_error_with_bounded_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CE_RUNNER_USER_AGENT_LLM_TIMEOUT_S", "30")
    captured: list[dict[str, object]] = []
    create = MagicMock(side_effect=TimeoutError("read timed out"))
    sdk = _make_fake_openai(create, captured)

    with (
        patch.dict(sys.modules, {"openai": sdk}),
        patch.object(agent.time, "sleep") as pause,
    ):
        reply = agent._call_user_agent_llm(_UA_CONFIG, "persona", [])

    assert reply is None
    assert (
        agent.last_agent_error()
        == "user_agent_llm_failed_after_10_retries: TimeoutError"
    )
    assert create.call_count == 10
    assert pause.call_count == 10
    assert len(captured) == 1
    assert captured[0]["timeout"] == 30.0
    assert captured[0]["max_retries"] == 0
