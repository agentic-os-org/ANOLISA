"""Regression tests for LLM request timeout and response guards in analyze.py."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import analyze  # noqa: E402
from generate_trial_reports import _LLM_TIMEOUT  # noqa: E402


def test_llm_classify_failure_passes_timeout_and_guards_empty_choices() -> None:
    captured_kwargs: list[dict] = []

    class FakeCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(choices=[])

    class FakeOpenAI:
        def __init__(self, **kwargs):
            captured_kwargs.append(kwargs)
            self.chat = SimpleNamespace(completions=FakeCompletions())

    with patch.object(analyze, "OpenAI", FakeOpenAI):
        result = analyze.llm_classify_failure(
            task_info={"task_id": "T1"},
            grading={"passed": False},
            trace_end={"status": "failed"},
            api_key="sk-test",
            base_url="https://example.com/v1",
            model_id="test-model",
        )

    assert captured_kwargs == [
        {
            "api_key": "sk-test",
            "base_url": "https://example.com/v1",
            "timeout": _LLM_TIMEOUT,
        }
    ]
    assert result["category"] == "other"
