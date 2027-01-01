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


def loads_unique_json(
    raw: str | bytes,
    *,
    source: str = "JSON input",
    decoder: Callable[..., Any] | None = None,
) -> Any:
    """Decode JSON while rejecting repeated keys.

    ``decoder`` defaults to this module's ``json.loads``; callers may pass
    their own module's loader so existing patch points and recursion errors
    remain observable.
    """
    loads = decoder if decoder is not None else json.loads
    return loads(raw, object_pairs_hook=lambda pairs: unique_fields(pairs, source))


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
            offset = rows = 0
            for block in _checked_chunks(iter(text), update):
                for line in block.splitlines():
                    try:
                        row = decode_input_json(line, nesting_error, dataset_fields)
                    except json.JSONDecodeError as exc:
                        _relocate(exc, offset, rows)
                        raise
                    rows += 1
                    if not isinstance(row, dict):
                        raise ValueError(f"Expected an object in {source} at row {rows}")
                    yield row
                    offset += len(line) + 1
                # All splitlines() delimiters except CRLF occupy one character.
                if block.endswith("\r\n"):
                    offset += 1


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


def _relocate(error: json.JSONDecodeError, offset: int, lines: int, column: int = 0) -> None:
    """Translate a fragment's decoder error to document coordinates."""
    if error.lineno == 1:
        error.colno += column
    error.lineno += lines
    error.pos += offset
    error.args = (f"{error.msg}: line {error.lineno} column {error.colno} (char {error.pos})",)


_NUMBER_TAILS = ("", ".", "e", "E", "e+", "e-", "E+", "E-")


def _incomplete(error: json.JSONDecodeError) -> bool:
    """Can appending text repair this error? Don't drain the stream on bad syntax."""
    if error.pos == len(error.doc) or error.msg.startswith("Unterminated string"):
        return True
    # Only a partial literal, number or escape can fail before the end of the buffer.
    if len(error.doc) - error.pos > len("-Infinity"):
        return False
    tail = error.doc[error.pos:]
    if error.msg == "Expecting value":
        return any(word.startswith(tail) for word in ("true", "false", "null", "NaN", "Infinity", "-Infinity"))
    if error.msg.startswith("Invalid \\u"):
        return re.fullmatch(r"u[0-9a-fA-F]{0,4}", tail) is not None
    return error.msg == "Expecting ',' delimiter" and tail in _NUMBER_TAILS


def _continuations(prefix: str, chunks: Iterator[str]) -> Iterator[str]:
    """Batch short reads without going past a possible end of this member."""
    if prefix[0] not in '[{"':
        for part in chunks:
            yield part
            if not part.isdigit():
                return
        return

    # Only the outer closing token ends a batch. Leave syntax validation to json.
    depth = 0
    quoted = escaped = False
    part = prefix
    while part:
        for char in part:
            if escaped:
                escaped = False
            elif char == '"':
                quoted = not quoted
            elif quoted:
                escaped = char == "\\"
            elif char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
            if not quoted and depth == 0:
                return
        part = next(chunks, "")
        if part:
            yield part


def iter_json_entries(
    chunks: Iterator[str],
    nesting_error: ValueError,
    fields: Callable[[list[tuple[str, Any]]], dict[str, Any]],
    *,
    dataset: bool = False,
) -> Iterator[tuple[str | None, Any]]:
    """Decode one member at a time. Only prediction files may use a keyed map."""
    chunks = (chunk for chunk in chunks if chunk)  # Only iterator exhaustion signals EOF.
    buffer = ""
    pos = 0
    partial_integer = False

    def parse_int(digits: str) -> int:
        nonlocal partial_integer
        try:
            return int(digits)
        except ValueError:
            # A long integer prefix can reach Python's digit limit before
            # the fraction or exponent that makes it a float has arrived.
            partial_integer = any(buffer.endswith(digits + tail) for tail in _NUMBER_TAILS)
            raise

    decoder = json.JSONDecoder(object_pairs_hook=fields, parse_int=parse_int)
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
        _relocate(error, offset, lines, column)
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
        nonlocal pos, partial_integer
        if not peek():
            raise syntax("Expected a value", pos)
        while True:
            try:
                item, end = decoder.raw_decode(buffer, pos)
            except RecursionError as exc:
                raise nesting_error from exc
            except json.JSONDecodeError as exc:
                if not _incomplete(exc) or not grow():
                    raise syntax(exc.msg, exc.pos) from exc
                continue
            except ValueError:
                if not partial_integer or not grow():
                    raise
                partial_integer = False
                continue
            # A number can still acquire a fraction or exponent across reads.
            if buffer[end - 1].isdigit() and len(buffer) - end <= 2 and buffer[end:] in _NUMBER_TAILS:
                if grow():
                    continue
            pos = end
            return item

    def grow() -> bool:
        # Double the input between retries unless a member boundary comes first.
        nonlocal buffer, pos
        remaining = buffer[pos:]
        parts = [remaining]
        size = 0
        for chunk in _continuations(remaining, chunks):
            parts.append(chunk)
            size += len(chunk)
            if size >= len(remaining):
                break
        if not size:
            return False
        advance(pos)
        buffer = "".join(parts)
        pos = 0
        return True

    opening = peek()
    if opening != "[" and (dataset or opening != "{"):
        if dataset and not opening:
            raise syntax("Expecting value", pos)
        if dataset and opening == "\ufeff" and offset + pos == 0:
            raise syntax("Unexpected UTF-8 BOM (decode using utf-8-sig)", pos)
        scalar = value()
        if peek():
            raise syntax("Extra data", pos)
        if dataset:
            raise ValueError("Expected a JSON array of dataset rows")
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
