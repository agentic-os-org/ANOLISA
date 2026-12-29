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

"""Stream SWE datasets and predictions before a loader can discard duplicate fields."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any


class JSONInputError(ValueError):
    """A JSON object has ambiguous fields or exceeds the decoder's nesting limit."""


def unique_fields(pairs: list[tuple[str, Any]], source: str = "predictions") -> dict[str, Any]:
    """Reject repeated keys before JSON decoding drops a prediction or grading field."""
    fields: dict[str, Any] = {}
    for key, value in pairs:
        if key in fields:
            raise JSONInputError(f"Duplicate JSON key {key!r} in {source}")
        fields[key] = value
    return fields


def iter_dataset_json(source: Path, *, update: Callable[[bytes], None] | None = None) -> Iterator[dict[str, Any]]:
    """Read one row at a time. Preserve the original UTF-8 bytes for evaluation digests."""

    def dataset_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        return unique_fields(pairs, f"local dataset {source}")

    nesting_error = JSONInputError(f"Cannot read local dataset {source}: JSON nesting is too deep.")
    with source.open(encoding="utf-8", newline="") as text:
        if source.suffix == ".json":
            blocks = iter(lambda: text.read(64 * 1024), "")
            chunks = _checked_chunks(blocks, update)
            for _, row in iter_json_entries(chunks, nesting_error, dataset_fields, dataset=True):
                yield row
        else:
            # SWE-bench calls read_text().splitlines(), including Unicode separators.
            for block in _checked_chunks(iter(text), update):
                for line in block.splitlines():
                    yield decode_input_json(line, nesting_error, dataset_fields)


def _checked_chunks(blocks: Iterator[str], update: Callable[[bytes], None] | None) -> Iterator[str]:
    for block in blocks:
        if update is not None:
            update(block.encode("utf-8"))
        yield block


def decode_input_json(
    text: str, nesting_error: ValueError, fields: Callable[[list[tuple[str, Any]]], dict[str, Any]]
) -> Any:
    """Decode already-read text so stream errors cannot look like excessive nesting."""
    try:
        return json.loads(text, object_pairs_hook=fields)
    except RecursionError as exc:
        raise nesting_error from exc


def iter_json_entries(
    chunks: Iterator[str],
    nesting_error: ValueError,
    fields: Callable[[list[tuple[str, Any]]], dict[str, Any]],
    *,
    dataset: bool = False,
) -> Iterator[tuple[str | None, Any]]:
    """Decode one member at a time. Only prediction files may use a keyed map."""
    buffer = ""
    pos = 0
    decoder = json.JSONDecoder(object_pairs_hook=fields)
    token = re.compile(r"[^ \t\r\n]")

    offset = lines = column = 0

    def advance(count: int) -> None:
        # Keep document coordinates for CLI errors without retaining earlier text.
        nonlocal offset, lines, column
        offset += count
        lines += buffer.count("\n", 0, count)
        last = buffer.rfind("\n", 0, count)
        column = column + count if last < 0 else count - last - 1

    def syntax(message: str, index: int) -> json.JSONDecodeError:
        error = json.JSONDecodeError(message, buffer, index)
        if error.lineno == 1:
            error.colno += column
        error.lineno += lines
        error.pos += offset
        error.args = (f"{message}: line {error.lineno} column {error.colno} (char {error.pos})",)
        return error

    def peek() -> str:
        nonlocal buffer, pos
        while True:
            match = token.search(buffer, pos)
            if match:
                pos = match.start()
                return buffer[pos]
            advance(len(buffer))
            buffer = next(chunks, "")
            pos = 0
            if not buffer:
                return ""

    def value() -> Any:
        nonlocal buffer, pos
        if not peek():
            raise syntax("Expected a value", pos)
        while True:
            try:
                item, end = decoder.raw_decode(buffer, pos)
            except RecursionError as exc:
                raise nesting_error from exc
            except json.JSONDecodeError as exc:
                if not grow():
                    raise syntax(exc.msg, exc.pos) from exc
                continue
            # A number can still acquire a fraction or exponent across reads.
            if buffer[pos] in "-0123456789" and (end == len(buffer) or buffer[end] in ".eE") and grow():
                continue
            pos = end
            return item

    def grow() -> bool:
        # Double the available input before retrying even with short reads.
        nonlocal buffer, pos
        remaining = buffer[pos:]
        parts = [remaining]
        size = 0
        while size < len(remaining):
            chunk = next(chunks, "")
            if not chunk:
                break
            parts.append(chunk)
            size += len(chunk)
        if not size:
            return False
        advance(pos)
        buffer = "".join(parts)
        pos = 0
        return True

    opening = peek()
    if opening != "[" and (dataset or opening != "{"):
        if dataset:
            decode_input_json(buffer[pos:], nesting_error, fields)
            raise ValueError("Expected a JSON array of dataset rows")
        scalar = value()
        if peek():
            raise syntax("Extra data", pos)
        if not scalar:
            return
        raise ValueError(
            "Predictions must be a JSON object keyed by instance_id or a "
            f"list of prediction records, got {type(scalar).__name__}"
        )

    closing = "]" if opening == "[" else "}"
    seen: set[str] = set()
    duplicate: str | None = None
    pos += 1
    if peek() != closing:
        while True:
            key = None
            if opening == "{":
                if peek() != '"':
                    raise syntax("Expected a prediction key", pos)
                key = value()
                if peek() != ":":
                    raise syntax("Expected ':' after prediction key", pos)
                pos += 1
                # Include skipped entries and compare decoded keys, just like object_pairs_hook.
                if key in seen and duplicate is None:
                    duplicate = key
                seen.add(key)
            entry = value()
            if dataset and not isinstance(entry, dict):
                # A valid scalar is a shape error, but a prefix such as "nullx" is invalid JSON.
                if peek() not in (",", "]"):
                    raise syntax("Expected a row delimiter", pos)
                raise ValueError("Expected a dataset object")
            yield key, entry
            if peek() == closing:
                break
            if peek() != ",":
                raise syntax("Expected a comma between entries", pos)
            pos += 1
    pos += 1
    if duplicate is not None:
        raise ValueError(f"Duplicate JSON key {duplicate!r} in predictions")
    if peek():
        raise syntax("Extra data", pos)
