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

"""Regression tests for special-token literals in trace tool output."""

import json
from pathlib import Path

import pytest
import tiktoken

from swe_runner.trace_extraction.openclaw_jsonl import _tool_response_text_metrics, reconstruct_openclaw_jsonl_session
from swe_runner.trace_extraction.token_counting import count_tokens

SPECIAL_TOKEN_LITERALS = (
    "<|endoftext|>",
    "<|fim_prefix|>",
    "<|fim_middle|>",
    "<|fim_suffix|>",
    "<|endofprompt|>",
)


@pytest.mark.parametrize("literal", SPECIAL_TOKEN_LITERALS)
def test_count_tokens_treats_special_token_literal_as_plain_text(literal: str) -> None:
    count = count_tokens(literal)

    assert isinstance(count, int)
    assert count == len(tiktoken.get_encoding("cl100k_base").encode_ordinary(literal)) > 0


def test_tool_response_text_metrics_counts_special_token_literals_in_diff() -> None:
    text = "\n".join(f'+ marker = "{literal}"' for literal in SPECIAL_TOKEN_LITERALS)

    metrics = _tool_response_text_metrics([{"response": text}])

    assert metrics == {
        "tool_response_chars": len(text),
        "tool_response_lines": len(SPECIAL_TOKEN_LITERALS),
        "tool_response_tokens_approx": count_tokens(text),
    }
    assert isinstance(metrics["tool_response_tokens_approx"], int)
    assert metrics["tool_response_tokens_approx"] > 0


@pytest.mark.parametrize("text", ["", "plain text", "你好 🌍", "<|endoftext|>", "a <|fim_prefix|> b"])
def test_count_tokens_encodes_transcript_as_ordinary_text(text: str) -> None:
    expected = len(tiktoken.get_encoding("cl100k_base").encode_ordinary(text))
    assert count_tokens(text) == expected


def test_reconstruct_session_with_literal_special_token_in_tool_output(tmp_path: Path) -> None:
    response = "The fixture contains <|endoftext|> and <|fim_suffix|>."
    entries = [
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "toolCall", "id": "read-1", "name": "read", "arguments": {}}],
                "usage": {"input": 12, "output": 4},
            },
        },
        {
            "type": "message",
            "message": {
                "role": "toolResult",
                "toolCallId": "read-1",
                "toolName": "read",
                "content": [{"type": "text", "text": response}],
            },
        },
    ]
    session_file = tmp_path / "session.jsonl"
    session_file.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")

    trace = reconstruct_openclaw_jsonl_session(session_file)

    assert trace is not None
    assert trace["tool_result_count"] == 1
    assert trace["tool_result_tokens_approx"] == len(tiktoken.get_encoding("cl100k_base").encode_ordinary(response))
    assert trace["steps"][0]["tool_responses"][0]["response"] == response
