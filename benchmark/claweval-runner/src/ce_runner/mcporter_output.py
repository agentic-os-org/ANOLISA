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

"""Decode complete MCPorter output without executing JavaScript."""

from __future__ import annotations

import re

_NODE_WARNING_RE = re.compile(r"^\(node:\d+\) (?:\[DEP\d+\] )?[A-Za-z]+Warning: .*$")
_NODE_TRACE_WARNING_RE = re.compile(
    r"^\(Use `node --trace-warnings \.\.\.` to show where the warning was created\)$"
)


def output_lines(body: str) -> tuple[list[str], int, int]:
    """Return normalized lines and the range left after edge diagnostics."""

    # With 2>&1, Node can flush warnings after the tool writes stdout.
    # Trim only complete lines at the edges. Never join two JSON
    # fragments across a diagnostic or select one of several receipts.
    def diagnostic(line: str) -> bool:
        text = line.strip()
        return bool(_NODE_WARNING_RE.match(text) or _NODE_TRACE_WARNING_RE.match(text))

    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start, end = 0, len(lines)
    while start < end and (not lines[start].strip() or diagnostic(lines[start])):
        start += 1
    while end > start and (not lines[end - 1].strip() or diagnostic(lines[end - 1])):
        end -= 1
    return lines, start, end


_JS_SIMPLE_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "b": "\b",
    "f": "\f",
    "v": "\v",
    "0": "\0",
    "'": "'",
    '"': '"',
    "\\": "\\",
    "/": "/",
}


def _decode_js_string(body: str) -> str | None:
    out: list[str] = []
    i = 0
    while i < len(body):
        char = body[i]
        if char != "\\":
            out.append(char)
            i += 1
            continue
        i += 1
        if i >= len(body):
            return None
        escape = body[i]
        i += 1
        if escape in _JS_SIMPLE_ESCAPES:
            out.append(_JS_SIMPLE_ESCAPES[escape])
        elif escape == "x" and i + 2 <= len(body):
            try:
                out.append(chr(int(body[i : i + 2], 16)))
            except ValueError:
                return None
            i += 2
        elif escape == "u" and i + 4 <= len(body):
            try:
                out.append(chr(int(body[i : i + 4], 16)))
            except ValueError:
                return None
            i += 4
        elif escape == "\n":
            continue
        else:
            out.append(escape)
    return "".join(out)


def _parse_raw_text_expression(expr: str) -> str | None:
    pieces: list[str] = []
    i = 0
    while True:
        while i < len(expr) and expr[i].isspace():
            i += 1
        if i >= len(expr) or expr[i] not in "'\"":
            return None
        quote = expr[i]
        i += 1
        chars: list[str] = []
        while i < len(expr):
            char = expr[i]
            if char == "\\":
                if i + 1 >= len(expr):
                    return None
                chars.append(char)
                chars.append(expr[i + 1])
                i += 2
                continue
            if char == quote:
                i += 1
                break
            chars.append(char)
            i += 1
        else:
            return None
        decoded = _decode_js_string("".join(chars))
        if decoded is None:
            return None
        pieces.append(decoded)
        while i < len(expr) and expr[i].isspace():
            i += 1
        if i >= len(expr):
            break
        if expr[i] != "+":
            return None
        i += 1
    return "".join(pieces)


def _raw_result(payload: str) -> tuple[str, int] | None:
    """Read the single text block and the bridge status from Node inspect output."""
    prefix = re.match(
        r"""\s*\{\s*content:\s*\[\s*\{\s*type:\s*(['"])text\1,\s*text:\s*""",
        payload,
    )
    if not prefix:
        return None
    rest = payload[prefix.end() :]
    suffix = re.search(
        r"\}\s*\],\s*(?:isError:\s*false|"
        r"structuredContent:\s*\{\s*clawEvalStatus:\s*([45][0-9]{2})\s*\},"
        r"\s*isError:\s*true)\s*\}\s*$",
        rest,
    )
    if not suffix:
        return None
    text = _parse_raw_text_expression(rest[: suffix.start()])
    if text is None:
        return None
    return text, int(suffix[1]) if suffix[1] else 200


def unwrap_raw_mcporter(payload: str) -> str | None:
    result = _raw_result(payload)
    return result[0] if result and result[1] == 200 else None


def bridge_error_status(body: object) -> int | None:
    """A pipeline may exit zero even though the bridge returned an error."""
    if not isinstance(body, str) or "clawEvalStatus" not in body:
        return None
    lines, start, end = output_lines(body)
    payload = "\n".join(lines[start:end])
    # Match the entire single-field JSON receipt, including its value type.
    receipt = re.fullmatch(
        r'\s*\{\s*"clawEvalStatus"\s*:\s*([45][0-9]{2})\s*\}\s*', payload
    )
    if receipt:
        return int(receipt[1])
    raw = _raw_result(payload)
    return raw[1] if raw and raw[1] >= 400 else None
