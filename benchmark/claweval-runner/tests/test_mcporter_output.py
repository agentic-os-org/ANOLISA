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

"""Node inspect output from MCPorter keeps its literals and edge diagnostics."""

import pytest
from ce_runner.mcporter_output import (
    bridge_error_status,
    output_lines,
    unwrap_raw_mcporter,
)


def _inspect_payload(expression: str, *, status: int | None = None) -> str:
    tail = (
        "isError: false"
        if status is None
        else f"structuredContent: {{ clawEvalStatus: {status} }},\n  isError: true"
    )
    return (
        "{\n"
        "  content: [\n"
        "    {\n"
        "      type: 'text',\n"
        f"      text: {expression}\n"
        "    }\n"
        "  ],\n"
        f"  {tail}\n"
        "}\n"
    )


def _node_template(text: str) -> str:
    """Render a text block the way util.inspect quotes both quote styles."""
    escaped = []
    for char in text:
        if char == "\\":
            escaped.append("\\\\")
        elif char == "\n":
            escaped.append("\\n")
        elif char == "\r":
            escaped.append("\\r")
        elif char == "\t":
            escaped.append("\\t")
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            escaped.append(f"\\x{ord(char):02X}")
        else:
            escaped.append(char)
    return "`" + "".join(escaped) + "`"


GENERIC_WARNING = (
    "(node:4821) Warning: Use of deprecated API\n"
    "(Use `node --trace-warnings ...` to show where the warning was created)\n"
)
DEPRECATION_WARNING = (
    "(node:4821) [DEP0005] DeprecationWarning: Buffer() is deprecated\n"
    "(Use `node --trace-deprecation ...` to show where the warning was created)\n"
)


@pytest.mark.parametrize("warning", [GENERIC_WARNING, DEPRECATION_WARNING])
@pytest.mark.parametrize("position", ["before", "after", "both"])
def test_output_lines_trims_generic_and_deprecation_warnings(
    warning: str, position: str
) -> None:
    receipt = '{"clawEvalStatus": 404}'
    body = receipt + "\n"
    if position in ("before", "both"):
        body = warning + body
    if position in ("after", "both"):
        body = body + "\n" + warning
    lines, start, end = output_lines(body)
    assert "\n".join(lines[start:end]) == receipt


def test_output_lines_trims_diagnostics_with_crlf() -> None:
    body = (GENERIC_WARNING + '{"clawEvalStatus": 503}\n').replace("\n", "\r\n")
    lines, start, end = output_lines(body)
    assert "\n".join(lines[start:end]) == '{"clawEvalStatus": 503}'


def test_output_lines_keeps_warning_between_results() -> None:
    body = '{"first": 1}\n' + GENERIC_WARNING + '{"second": 2}\n'
    lines, start, end = output_lines(body)
    assert start == 0 and end == len(lines) - 1
    assert "Warning: Use of deprecated API" in "\n".join(lines[start:end])


def test_unwrap_keeps_quoted_and_split_literals() -> None:
    missing = '{"error": "Note mem_missing not found"}'
    assert unwrap_raw_mcporter(_inspect_payload(f"'{missing}'")) == missing
    assert unwrap_raw_mcporter(_inspect_payload('"don\'t"')) == "don't"
    split = (
        "'{\\n' +\n"
        "        '  \"error\": \"unavailable\"\\n' +\n"
        "        '}'"
    )
    assert unwrap_raw_mcporter(_inspect_payload(split)) == (
        '{\n  "error": "unavailable"\n}'
    )


@pytest.mark.parametrize(
    "text",
    [
        '{"error": "Call failed: can\'t reach upstream"}',
        (
            '{"query": "who said \\"it\'s fine\\"", "error": '
            '"Session search limit reached", "total": 0, "results": []}'
        ),
        "a'b\"c\nd\te\\f",
        "a'b\"c\x00\x1b\x7f",
        "a'b\"c\u2028\U0001f600",
        "a'b\"c" + "x" * 200,
    ],
)
def test_unwrap_decodes_node_template_literals(text: str) -> None:
    expression = _node_template(text)
    assert "`" in expression
    assert unwrap_raw_mcporter(_inspect_payload(expression)) == text


def test_unwrap_template_literal_escapes_backtick_and_dollar() -> None:
    raw = _inspect_payload("`a'b\"c\\`\\${d}`")
    assert unwrap_raw_mcporter(raw) == "a'b\"c`${d}"


def test_unwrap_template_literal_multiline_and_concatenated() -> None:
    multiline = _inspect_payload("`first 'line'\nsecond \"line\"`")
    assert unwrap_raw_mcporter(multiline) == "first 'line'\nsecond \"line\""
    mixed = _inspect_payload("`a'b\"c` +\n        ' tail'")
    assert unwrap_raw_mcporter(mixed) == "a'b\"c tail"


@pytest.mark.parametrize(
    "expression",
    [
        "`prefix ${other} suffix`",
        "`prefix ${`",
        "`unterminated",
        "`ok` + other",
        "`ok` + `unterminated",
    ],
)
def test_unwrap_rejects_template_expressions(expression: str) -> None:
    assert unwrap_raw_mcporter(_inspect_payload(expression)) is None


def test_bridge_error_status_reads_template_literal_receipt() -> None:
    text = '{"error": "Call failed: can\'t reach upstream"}'
    raw = _inspect_payload(_node_template(text), status=503)
    assert unwrap_raw_mcporter(raw) is None
    assert bridge_error_status(raw) == 503


def test_bridge_error_status_rejects_interpolated_receipt() -> None:
    raw = _inspect_payload("`${status}`", status=503)
    assert bridge_error_status(raw) is None


@pytest.mark.parametrize("warning", [GENERIC_WARNING, DEPRECATION_WARNING])
def test_bridge_error_status_trims_warnings_around_receipts(warning: str) -> None:
    assert bridge_error_status(warning + '{"clawEvalStatus": 404}\n') == 404
    assert bridge_error_status('{"clawEvalStatus": 404}\n' + warning) == 404
    raw = _inspect_payload(
        _node_template('{"error": "Call failed: can\'t reach upstream"}'), status=503
    )
    assert bridge_error_status(warning + raw + warning) == 503


def test_bridge_error_status_rejects_warning_inside_receipt() -> None:
    body = '{"clawEvalStatus":\n' + GENERIC_WARNING + "503}"
    assert bridge_error_status(body) is None
