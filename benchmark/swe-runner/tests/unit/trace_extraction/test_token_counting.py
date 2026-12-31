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


class _CharacterEncoding:
    """Small deterministic encoder for input-boundary tests."""

    def __init__(self, *, reject_surrogates: bool = False) -> None:
        self.reject_surrogates = reject_surrogates
        self.inputs: list[str] = []
        self.disallowed: list[object] = []

    def encode(self, text: str, *, disallowed_special: object = "all") -> list[str]:
        if not isinstance(text, str):
            raise TypeError("text must be a string")
        if self.reject_surrogates and any(0xD800 <= ord(char) <= 0xDFFF for char in text):
            raise UnicodeEncodeError("fake", text, 0, 1, "surrogate")
        self.inputs.append(text)
        self.disallowed.append(disallowed_special)
        return list(text)

    def encode_ordinary(self, text: str) -> list[str]:
        return list(text)


def _patch_character_encoder(monkeypatch: pytest.MonkeyPatch, *, reject_surrogates: bool = False) -> _CharacterEncoding:
    encoder = _CharacterEncoding(reject_surrogates=reject_surrogates)
    monkeypatch.setattr("swe_runner.trace_extraction.token_counting._encoding", lambda: encoder)
    return encoder


def test_count_tokens_returns_zero_for_non_text_trace_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_character_encoder(monkeypatch)
    values = (None, True, False, 0, -7, 1.5, float("nan"), float("inf"), [], {}, {"text": "hello"})

    for value in values:
        result = count_tokens(value)
        assert result == 0


def test_count_tokens_decodes_byte_oriented_trace_values(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_character_encoder(monkeypatch)
    values = (
        (b"plain", "plain"),
        (bytearray(b"mutable"), "mutable"),
        (memoryview(b"view"), "view"),
        (b"bad\xffutf8", "bad\ufffdutf8"),
    )

    for value, expected in values:
        assert count_tokens(value) == len(expected), repr(value)


def test_count_tokens_treats_bom_as_payload_text(monkeypatch: pytest.MonkeyPatch) -> None:
    encoder = _patch_character_encoder(monkeypatch)

    assert count_tokens(b"\xef\xbb\xbfpayload") == len("\ufeffpayload")
    assert encoder.inputs == ["\ufeffpayload"]


def test_count_tokens_repairs_lone_surrogates_before_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    encoder = _patch_character_encoder(monkeypatch, reject_surrogates=True)

    assert count_tokens("left\ud800right") == len("left\ufffdright")
    assert encoder.inputs == ["left\ufffdright"]


def test_count_tokens_keeps_a_valid_surrogate_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    encoder = _patch_character_encoder(monkeypatch)

    assert count_tokens("smile \ud83d\ude00") == len("smile 😀")
    assert encoder.inputs == ["smile 😀"]


def test_count_tokens_skips_empty_values_without_loading_encoder(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_if_loaded() -> _CharacterEncoding:
        raise AssertionError("the lazy encoder should not load for empty input")

    monkeypatch.setattr("swe_runner.trace_extraction.token_counting._encoding", fail_if_loaded)
    for value in ("", b"", bytearray(), memoryview(b"")):
        assert count_tokens(value) == 0, repr(value)


def test_count_tokens_passes_an_empty_disallowed_special_set(monkeypatch: pytest.MonkeyPatch) -> None:
    encoder = _patch_character_encoder(monkeypatch)

    assert count_tokens("<|endoftext|>") == len("<|endoftext|>")
    assert encoder.disallowed == [()]


def test_count_tokens_accepts_a_string_subclass(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_character_encoder(monkeypatch)

    class TraceText(str):
        pass

    assert count_tokens(TraceText("subclass")) == len("subclass")


def test_count_tokens_returns_an_integer_for_every_supported_input(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_character_encoder(monkeypatch)
    values = ("text", b"bytes", bytearray(b"array"), memoryview(b"memory"), None, 42)

    for value in values:
        result = count_tokens(value)
        if isinstance(value, (str, bytes, bytearray, memoryview)) and value:
            assert result > 0
        else:
            assert result == 0
        assert isinstance(result, int)
