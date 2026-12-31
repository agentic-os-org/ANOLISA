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

"""JavaScript string escapes in raw mcporter inspect output."""

from __future__ import annotations

import pytest

from ce_runner.mcporter_output import _decode_js_string, _parse_raw_text_expression, unwrap_raw_mcporter


def _raw_payload(expr: str, status: int | None = None) -> str:
    suffix = "isError: false" if status is None else f"structuredContent: {{ clawEvalStatus: {status} }}, isError: true"
    return "{ content: [ { type: 'text', text: " + expr + " } ], " + suffix + " }"


def test_unicode_code_point_escape_decodes_astral_text() -> None:
    for expr in ("'\\u{1F600}'", '"\\u{1F600}"', "'\\u{1f600}'"):
        assert _decode_js_string(expr[1:-1]) == "\U0001f600"
        assert _parse_raw_text_expression(expr) == "\U0001f600"


def test_surrogate_pair_escape_decodes_one_character() -> None:
    for expr in ("'\\uD83D\\uDE00'", "'\\ud83d\\ude00'"):
        decoded = _decode_js_string(expr[1:-1])
        assert decoded == "\U0001f600"
        assert len(decoded) == 1


def test_surrogate_pair_is_preserved_through_raw_payload() -> None:
    payload = _raw_payload("'\\uD83D\\uDE00'")
    assert unwrap_raw_mcporter(payload) == "\U0001f600"
    for code in ("\U0001f600",):
        assert len(code) == 1


def test_raw_payload_requires_complete_unicode_after_joining() -> None:
    for expr in ("'bad\ud800'", r"'\u{D800}'", r"'\uDC00'", r"'a' + '\uD800' + 'b'"):
        assert _parse_raw_text_expression(expr) is None
        assert unwrap_raw_mcporter(_raw_payload(expr)) is None


def test_surrogate_pair_can_span_raw_fragments() -> None:
    expr = r"'图\uD83D' + `\uDE00`"
    assert unwrap_raw_mcporter(_raw_payload(expr)) == "图😀"



def test_lone_surrogate_escape_remains_a_single_code_unit() -> None:
    decoded = _decode_js_string("\\uD800")
    assert decoded == "\ud800"
    assert len(decoded) == 1


def test_invalid_unicode_escapes_are_rejected() -> None:
    invalid = [
        "\\u",
        "\\u1",
        "\\u12",
        "\\u123",
        "\\uZZZZ",
        "\\u{}",
        "\\u{",
        "\\u{110000}",
        "\\u{1234567}",
        "\\u{12G4}",
        "\\uD83D\\uZZZZ",
    ]
    for body in invalid:
        assert _decode_js_string(body) is None
        assert _parse_raw_text_expression("'" + body + "'") is None


def test_invalid_hex_escape_is_rejected() -> None:
    for body in ("\\x", "\\x1", "\\xZZ", "\\x0g"):
        assert _decode_js_string(body) is None
        assert _parse_raw_text_expression("'" + body + "'") is None


def test_line_continuations_join_without_a_separator() -> None:
    cases = [
        ("a\\\nb", "ab"),
        ("a\\\r\nb", "ab"),
        ("a\\\rb", "ab"),
        ("a\\\u2028b", "ab"),
        ("a\\\u2029b", "ab"),
    ]
    for body, expected in cases:
        assert _decode_js_string(body) == expected
        assert _parse_raw_text_expression("'" + body + "'") == expected


def test_raw_line_terminators_inside_string_literals_are_rejected() -> None:
    for terminator in ("\n", "\r", "\u2028", "\u2029"):
        expr = "'a" + terminator + "b'"
        assert _parse_raw_text_expression(expr) is None
    for terminator in ("\n", "\r"):
        payload = _raw_payload("'a" + terminator + "b'")
        assert unwrap_raw_mcporter(payload) is None


def test_adjacent_quoted_fragments_still_concatenate() -> None:
    expr = "'a' + \"b\\u{1F600}\" + 'c'"
    assert _parse_raw_text_expression(expr) == "ab\U0001f600c"
    for piece in ("a", "b", "c"):
        assert piece in _parse_raw_text_expression(expr)


def test_raw_payload_with_escaped_newline_still_unwraps() -> None:
    payload = _raw_payload("'line1\\nline2'")
    result = unwrap_raw_mcporter(payload)
    assert result == "line1\nline2"
    for line in result.splitlines():
        assert line in {"line1", "line2"}
