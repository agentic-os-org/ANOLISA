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

"""Regression tests for UserAgent failures in ClawEval dialogues."""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import agent


@pytest.fixture(autouse=True)
def _clear_error():
    agent._clear_agent_error()
    yield
    agent._clear_agent_error()


def _failing_openai(exc: Exception) -> MagicMock:
    sdk = MagicMock()
    sdk.OpenAI.return_value.chat.completions.create.side_effect = exc
    return sdk


def _replying_openai(text: str) -> MagicMock:
    sdk = MagicMock()
    response = MagicMock()
    response.choices[0].message.content = text
    sdk.OpenAI.return_value.chat.completions.create.return_value = response
    return sdk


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


def test_ua_outage_marks_failed_dialogue_as_error(tmp_path):
    task = _write_task(tmp_path)
    transcript = _write_transcript(tmp_path)
    sdk = _failing_openai(TimeoutError())
    cfg = {"model_id": "offline", "api_key": "offline", "base_url": "http://localhost"}

    with (
        patch.dict("sys.modules", {"openai": sdk}),
        patch.object(agent, "run_agent", return_value=str(transcript)),
        patch.object(agent.time, "sleep") as pause,
        patch.object(agent, "_run_agent_continue") as continue_run,
    ):
        session = agent.run_agent_with_user_agent("C01-t1", str(task), 10, cfg)

    assert not session
    assert "user_agent_llm_failed_after_10_retries" in agent.last_agent_error()
    assert sdk.OpenAI.return_value.chat.completions.create.call_count == 10
    assert pause.call_count == 10
    continue_run.assert_not_called()
    assert transcript.is_file()


def test_ua_blank_reply_is_an_error_not_satisfaction(tmp_path):
    task = _write_task(tmp_path)
    transcript = _write_transcript(tmp_path)
    sdk = _replying_openai("   ")
    cfg = {"model_id": "offline", "api_key": "offline", "base_url": "http://localhost"}

    with (
        patch.dict("sys.modules", {"openai": sdk}),
        patch.object(agent, "run_agent", return_value=str(transcript)),
    ):
        session = agent.run_agent_with_user_agent("C01-t1", str(task), 10, cfg)

    assert not session
    assert agent.last_agent_error() == "user_agent_llm_empty_response"


def test_ua_missing_openai_reports_unavailable(tmp_path):
    cfg = {"model_id": "offline", "api_key": "offline", "base_url": "http://localhost"}

    with patch.dict("sys.modules", {"openai": None}):
        reply = agent._call_user_agent_llm(cfg, "persona", [])

    assert reply is None
    assert "user_agent_llm_unavailable" in agent.last_agent_error()


@pytest.mark.parametrize(
    ("exc_cls", "secret"),
    [
        (ValueError, "sk-secret-value"),
        (RuntimeError, "http://internal-secret"),
    ],
)
def test_ua_client_init_error_returns_none_without_leaking_config(exc_cls, secret, capsys):
    sdk = MagicMock()
    sdk.OpenAI.side_effect = exc_cls(secret)
    cfg = {
        "model_id": "offline",
        "api_key": "sk-config-key",
        "base_url": "http://internal-config-host",
    }

    with (
        patch.dict("sys.modules", {"openai": sdk}),
        patch.object(agent.time, "sleep") as pause,
    ):
        reply = agent._call_user_agent_llm(cfg, "persona", [])

    assert reply is None
    err = agent.last_agent_error()
    assert err == f"user_agent_llm_init_failed: {exc_cls.__name__}"
    captured = capsys.readouterr()
    for hidden in (secret, cfg["api_key"], cfg["base_url"]):
        assert hidden not in err
        assert hidden not in captured.out
        assert hidden not in captured.err
    pause.assert_not_called()
    sdk.OpenAI.return_value.chat.completions.create.assert_not_called()


@pytest.mark.parametrize(
    ("exc_cls", "secret"),
    [
        (ValueError, "sk-secret-value"),
        (RuntimeError, "http://internal-secret"),
    ],
)
def test_ua_client_init_error_marks_dialogue_as_error(tmp_path, exc_cls, secret):
    task = _write_task(tmp_path)
    transcript = _write_transcript(tmp_path)
    sdk = MagicMock()
    sdk.OpenAI.side_effect = exc_cls(secret)
    progress = agent.DialogueProgress()
    cfg = {
        "model_id": "offline",
        "api_key": "sk-config-key",
        "base_url": "http://internal-config-host",
    }

    with (
        patch.dict("sys.modules", {"openai": sdk}),
        patch.object(agent, "run_agent", return_value=str(transcript)),
        patch.object(agent.time, "sleep") as pause,
        patch.object(agent, "_run_agent_continue") as continue_run,
    ):
        session = agent.run_agent_with_user_agent(
            "C01-t1", str(task), 10, cfg, progress=progress
        )

    assert not session
    err = agent.last_agent_error()
    assert err == f"user_agent_llm_init_failed: {exc_cls.__name__}"
    assert secret not in err
    assert cfg["api_key"] not in err
    assert cfg["base_url"] not in err
    assert not progress.done and progress.rounds == 0
    assert transcript.is_file()
    pause.assert_not_called()
    continue_run.assert_not_called()


@pytest.mark.parametrize("reason", ["length", "content_filter"])
@pytest.mark.parametrize("text", ["Move the meeting to", "[DONE]"])
def test_ua_interrupted_choice_cannot_continue_or_end_dialogue(tmp_path, reason, text):
    task = _write_task(tmp_path)
    transcript = _write_transcript(tmp_path)
    sdk = _replying_openai(text)
    create = sdk.OpenAI.return_value.chat.completions.create
    create.return_value.choices[0].finish_reason = reason
    progress = agent.DialogueProgress()
    cfg = {"model_id": "offline", "api_key": "offline", "base_url": "http://localhost"}

    with (
        patch.dict("sys.modules", {"openai": sdk}),
        patch.object(agent, "run_agent", return_value=str(transcript)),
        patch.object(agent, "_run_agent_continue", return_value="") as follow_up,
    ):
        session = agent.run_agent_with_user_agent(
            "C01-t1", str(task), 10, cfg, progress=progress
        )

    assert agent.last_agent_error() == f"user_agent_llm_incomplete: {reason}"
    assert not session
    assert not progress.done and progress.rounds == 0
    assert transcript.is_file()
    follow_up.assert_not_called()
    create.assert_called_once()


@pytest.mark.parametrize("reason", ["stop", None])
def test_ua_interrupted_choice_check_preserves_normal_reply(reason):
    sdk = _replying_openai("Friday")
    sdk.OpenAI.return_value.chat.completions.create.return_value.choices[
        0
    ].finish_reason = reason
    cfg = {"model_id": "offline", "api_key": "offline", "base_url": "http://localhost"}
    with patch.dict("sys.modules", {"openai": sdk}):
        assert agent._call_user_agent_llm(cfg, "p", []) == "Friday"
    assert not agent.last_agent_error()


def test_ua_done_still_completes_dialogue(tmp_path):
    task = _write_task(tmp_path)
    transcript = _write_transcript(tmp_path)
    sdk = _replying_openai("[DONE]")
    cfg = {"model_id": "offline", "api_key": "offline", "base_url": "http://localhost"}

    with (
        patch.dict("sys.modules", {"openai": sdk}),
        patch.object(agent, "run_agent", return_value=str(transcript)),
    ):
        session = agent.run_agent_with_user_agent("C01-t1", str(task), 10, cfg)

    assert session == str(transcript)
    assert agent.last_agent_error() == ""
