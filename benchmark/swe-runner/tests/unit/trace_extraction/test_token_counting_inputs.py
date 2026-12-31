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

"""Regression coverage for malformed token-counting inputs."""

from __future__ import annotations

import math

import pytest

from swe_runner.trace_extraction import token_counting
from swe_runner.trace_extraction.token_counting import count_tokens


class _RecordingEncoder:
    """Deterministic stand-in that exposes the tokenizer boundary."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.options: list[object] = []

    def encode(self, text: str, *, disallowed_special: object = "all") -> list[str]:
        if not isinstance(text, str):
            raise TypeError("expected text")
        self.calls.append(text)
        self.options.append(disallowed_special)
        return list(text)


def _install_encoder(monkeypatch: pytest.MonkeyPatch) -> _RecordingEncoder:
    encoder = _RecordingEncoder()
    monkeypatch.setattr(token_counting, "_encoding", lambda: encoder)
    return encoder


def test_count_tokens_skips_malformed_scalar_values(monkeypatch: pytest.MonkeyPatch) -> None:
    encoder = _install_encoder(monkeypatch)
    values = (
        None,
        True,
        False,
        0,
        -1,
        1.25,
        math.nan,
        math.inf,
        -math.inf,
        10**5000,
    )

    for value in values:
        result = count_tokens(value)
        if isinstance(value, str):
            assert result > 0
        else:
            assert result == 0, repr(value)
    assert encoder.calls == []
    assert encoder.options == []


def test_count_tokens_does_not_stringify_nested_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    encoder = _install_encoder(monkeypatch)
    values = (
        {"text": "nested"},
        {"usage": {"input": 3, "output": 4}},
        ["text"],
        ("text",),
        {"text", "other"},
    )

    for value in values:
        assert count_tokens(value) == 0, repr(value)
    assert encoder.calls == []
    assert isinstance(encoder.calls, list)
    assert len(values) == 5


def test_count_tokens_replaces_invalid_utf8_sequences(monkeypatch: pytest.MonkeyPatch) -> None:
    encoder = _install_encoder(monkeypatch)
    values = (
        (b"\xff", "\ufffd"),
        (b"prefix\xc3suffix", "prefix\ufffdsuffix"),
        (b"\xe2\x28\xa1", "\ufffd(\ufffd"),
        (b"valid\xe2\x82\xac", "valid€"),
        (b"\xef\xbb\xbf", "\ufeff"),
        (b"\x80\x80\x80", "\ufffd\ufffd\ufffd"),
    )

    for raw, expected in values:
        result = count_tokens(raw)
        if "\ufffd" in expected:
            assert encoder.calls[-1] == expected
        assert result == len(expected), repr(raw)
        assert isinstance(result, int)
        assert result >= 0


def test_count_tokens_handles_a_released_memoryview(monkeypatch: pytest.MonkeyPatch) -> None:
    encoder = _install_encoder(monkeypatch)
    view = memoryview(b"released")
    view.release()

    assert count_tokens(view) == 0
    assert encoder.calls == []
    assert encoder.options == []


def test_count_tokens_normalizes_surrogate_shapes(monkeypatch: pytest.MonkeyPatch) -> None:
    encoder = _install_encoder(monkeypatch)
    values = (
        ("pair \ud83d\ude00", "pair 😀"),
        ("high\ud800", "high\ufffd"),
        ("low\udfff", "low\ufffd"),
        ("mixed\ud800\udfff", "mixed\U000103ff"),
    )

    for value, expected in values:
        result = count_tokens(value)
        assert result == len(expected), repr(value)
        assert isinstance(result, int)
        if encoder.calls[-1] != expected:
            raise AssertionError(f"normalized input {encoder.calls[-1]!r} != {expected!r}")
    assert len(encoder.calls) == len(values)
    assert all(option == () for option in encoder.options)


def test_encode_count_retries_after_an_encoder_unicode_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FlakyEncoder:
        def encode(self, text: str, *, disallowed_special: object = "all") -> list[str]:
            calls.append(text)
            if len(calls) == 1:
                raise UnicodeEncodeError("fake", text, 0, 1, "transient rejection")
            return list(text)

    monkeypatch.setattr(token_counting, "_encoding", lambda: FlakyEncoder())

    assert token_counting._encode_count("safe") == 4
    assert calls == ["safe", "safe"]
    assert len(calls) == 2
    assert all(isinstance(text, str) for text in calls)


def test_count_tokens_does_not_load_encoder_for_empty_text(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_if_loaded() -> _RecordingEncoder:
        raise AssertionError("empty input must not initialize tiktoken")

    monkeypatch.setattr(token_counting, "_encoding", fail_if_loaded)
    values = ("", b"", bytearray(), memoryview(b""))

    for value in values:
        assert count_tokens(value) == 0, repr(value)
    assert len(values) == 4


def test_count_tokens_keeps_transport_markers_and_special_literals(monkeypatch: pytest.MonkeyPatch) -> None:
    encoder = _install_encoder(monkeypatch)
    values = ("\ufeffheader", b"\xef\xbb\xbfheader", "<|endoftext|>")

    for value in values:
        result = count_tokens(value)
        if isinstance(value, bytes):
            expected = "\ufeffheader"
        else:
            expected = value
        assert result == len(expected)
        assert encoder.options[-1] == ()
    assert len(encoder.calls) == len(values)


def test_count_tokens_accepts_bytes_subclasses(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_encoder(monkeypatch)

    class SqliteBytes(bytes):
        pass

    values = (
        SqliteBytes(b"row"),
        SqliteBytes(b"\xe8\x8c\xb6"),
        SqliteBytes(b""),
        SqliteBytes(b"\xff"),
    )
    for value in values:
        result = count_tokens(value)
        if value == b"row":
            assert result == len("row")
        elif value == b"":
            assert result == 0
        elif value == b"\xff":
            assert result == len("\ufffd")
        else:
            assert result == len("茶")
        assert isinstance(result, int)
    assert len(values) == 4


def test_count_tokens_reads_non_contiguous_memoryviews(monkeypatch: pytest.MonkeyPatch) -> None:
    encoder = _install_encoder(monkeypatch)
    view = memoryview(b"012345")[::2]

    assert count_tokens(view) == 3
    assert encoder.calls == ["024"]
    assert encoder.options == [()]
    assert isinstance(view, memoryview)
    assert view.ndim == 1


def test_count_tokens_does_not_mutate_mutable_buffers(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_encoder(monkeypatch)
    value = bytearray(b"stable")
    snapshot = value[:]

    assert count_tokens(value) == len(snapshot)
    if value != snapshot:
        raise AssertionError(f"input buffer changed from {snapshot!r} to {value!r}")
    assert value == bytearray(b"stable")
    assert snapshot == bytearray(b"stable")
    assert isinstance(snapshot, bytearray)
