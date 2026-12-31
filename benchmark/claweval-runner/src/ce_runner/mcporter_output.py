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

_NODE_WARNING_RE = re.compile(r"^\(node:\d+\) (?:\[DEP\d+\] )?(?:[A-Za-z]+)?Warning: .*$")
_NODE_TRACE_WARNING_RE = re.compile(
    r"^\(Use `node --trace-[a-z-]+ \.\.\.` to show where the warning was created\)$"
)


def _is_node_diagnostic(line: str) -> bool:
    text = line.strip()
    if _NODE_WARNING_RE.match(text):
        return True
    return bool(_NODE_TRACE_WARNING_RE.match(text))


def output_lines(body: str) -> tuple[list[str], int, int]:
    """Return normalized lines and the range left after edge diagnostics."""

    # With 2>&1, Node can flush warnings after the tool writes stdout.
    # Trim only complete lines at the edges. Never join two JSON
    # fragments across a diagnostic or select one of several receipts.
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start, end = 0, len(lines)
    while start < end and (not lines[start].strip() or _is_node_diagnostic(lines[start])):
        start += 1
    while end > start and (not lines[end - 1].strip() or _is_node_diagnostic(lines[end - 1])):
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
    "`": "`",
    "$": "$",
    "\\": "\\",
    "/": "/",
}


def _decode_js_hex(body: str, start: int, width: int) -> tuple[int, int] | None:
    digits = body[start : start + width]
    if len(digits) != width:
        return None
    for char in digits:
        if char not in "0123456789abcdefABCDEF":
            return None
    return int(digits, 16), start + width


def _decode_js_codepoint(body: str, start: int) -> tuple[int, int] | None:
    end = body.find("}", start + 1)
    if end < 0:
        return None
    digits = body[start + 1 : end]
    if not 1 <= len(digits) <= 6:
        return None
    for char in digits:
        if char not in "0123456789abcdefABCDEF":
            return None
    value = int(digits, 16)
    if value > 0x10FFFF:
        return None
    return value, end + 1


def _decode_js_unicode(body: str, index: int) -> tuple[str, int] | None:
    if index < len(body) and body[index] == "{":
        parsed = _decode_js_codepoint(body, index)
        if parsed is None:
            return None
        return chr(parsed[0]), parsed[1]
    parsed = _decode_js_hex(body, index, 4)
    if parsed is None:
        return None
    value, next_index = parsed
    if 0xD800 <= value <= 0xDBFF and body[next_index : next_index + 2] == "\\u":
        low = _decode_js_hex(body, next_index + 2, 4)
        if low is not None and 0xDC00 <= low[0] <= 0xDFFF:
            combined = 0x10000 + ((value - 0xD800) << 10) + (low[0] - 0xDC00)
            return chr(combined), low[1]
    return chr(value), next_index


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
        elif escape == "x":
            parsed = _decode_js_hex(body, i, 2)
            if parsed is None:
                return None
            out.append(chr(parsed[0]))
            i = parsed[1]
        elif escape == "u":
            parsed_unicode = _decode_js_unicode(body, i)
            if parsed_unicode is None:
                return None
            decoded, i = parsed_unicode
            out.append(decoded)
        elif escape == "\n":
            continue
        elif escape == "\r":
            if i < len(body) and body[i] == "\n":
                i += 1
            continue
        elif escape in ("\u2028", "\u2029"):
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
        if i >= len(expr) or expr[i] not in "'\"`":
            return None
        quote = expr[i]
        i += 1
        chars: list[str] = []
        while i < len(expr):
            char = expr[i]
            if char == "\\":
                if i + 1 >= len(expr):
                    return None
                if expr[i + 1] == "\r" and i + 2 < len(expr) and expr[i + 2] == "\n":
                    chars.append("\\\r\n")
                    i += 3
                    continue
                chars.append(char)
                chars.append(expr[i + 1])
                i += 2
                continue
            if char in "\n\r\u2028\u2029" and quote != "`":
                return None
            if (
                quote == "`"
                and char == "$"
                and i + 1 < len(expr)
                and expr[i + 1] == "{"
            ):
                return None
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
    text = "".join(pieces)
    if not re.search(r"[\ud800-\udfff]", text):
        return text
    # JavaScript concatenates UTF-16 code units. A pair can cross a
    # literal boundary, so combine it only after joining all fragments.
    try:
        return text.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le")
    except UnicodeDecodeError:
        return None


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
    lines, start, end = output_lines(payload)
    result = _raw_result("\n".join(lines[start:end]))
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
