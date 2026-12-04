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

"""Regression tests for counting tokens in text containing special-token literals."""

import pytest

from swe_runner.trace_extraction.openclaw_jsonl import _tool_response_text_metrics
from swe_runner.trace_extraction.token_counting import count_tokens


@pytest.mark.parametrize(
    "literal",
    [
        "<|endoftext|>",
        "<|fim_prefix|>",
        "<|fim_middle|>",
        "<|fim_suffix|>",
        "<|endofprompt|>",
    ],
)
def test_count_tokens_allows_special_token_literals(literal: str) -> None:
    text = f"before {literal} after"
    assert count_tokens(text) > count_tokens("before  after")


def test_count_tokens_handles_empty_and_plain_text() -> None:
    assert count_tokens("") == 0
    assert count_tokens("hello world") == 2


def test_tool_response_metrics_survive_special_token_literals() -> None:
    response_text = "diff --git a/tok.py b/tok.py\n+EOS = '<|endoftext|>'\n+FIM = '<|fim_prefix|>'\n"
    metrics = _tool_response_text_metrics([{"response": response_text}])
    assert metrics["tool_response_chars"] == len(response_text)
    assert metrics["tool_response_lines"] == 3
    assert metrics["tool_response_tokens_approx"] == count_tokens(response_text)
    assert metrics["tool_response_tokens_approx"] > 0
