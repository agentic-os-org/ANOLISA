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

"""Token counting helpers for trace metrics."""

from __future__ import annotations

from functools import lru_cache

import tiktoken

_ENCODING_NAME = "cl100k_base"


@lru_cache(maxsize=1)
def _encoding() -> tiktoken.Encoding:
    return tiktoken.get_encoding(_ENCODING_NAME)


def _decode_bytes(value: bytes | bytearray | memoryview) -> str | None:
    """Decode a byte-oriented trace value without aborting on bad UTF-8."""
    try:
        return bytes(value).decode("utf-8", errors="replace")
    except (TypeError, ValueError):
        # A released memoryview can fail during conversion even though its
        # type is otherwise supported. Treat it like any other unusable field.
        return None


def _coerce_text(value: object) -> str | None:
    """Return textual input, preserving valid strings and decoding buffers."""
    # Keep this boundary close to the tokenizer so every trace source gets the
    # same policy instead of independently stringifying malformed JSON values.
    if isinstance(value, str):
        return value
    if isinstance(value, bytes | bytearray | memoryview):
        return _decode_bytes(value)
    # Token counts describe transcript text. Numbers, mappings, and sentinels
    # are malformed metadata rather than text that should be stringified.
    return None


def _repair_surrogates(text: str) -> str:
    """Replace lone UTF-16 surrogates while retaining valid surrogate pairs."""
    for character in text:
        codepoint = ord(character)
        if 0xD800 <= codepoint <= 0xDFFF:
            return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return text


def _encode_count(text: str) -> int:
    """Encode plain text and retry once if an alternate encoder rejects Unicode."""
    try:
        encoded = _encoding().encode(text, disallowed_special=())
    except UnicodeError:
        encoded = _encoding().encode(_repair_surrogates(text), disallowed_special=())
    return len(encoded)


def count_tokens(value: object) -> int:
    """Count textual input and return zero for malformed non-text trace fields."""
    # Empty text has no tokens and should not force lazy encoder initialization.
    # This matters for malformed rows that contain only an empty response.
    text = _coerce_text(value)
    if text is None or not text:
        return 0
    return _encode_count(_repair_surrogates(text))
