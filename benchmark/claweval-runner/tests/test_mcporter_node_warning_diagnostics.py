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

"""Node warning diagnostics at mcporter output edges."""

from __future__ import annotations

from ce_runner.mcporter_output import bridge_error_status, output_lines, unwrap_raw_mcporter


WARNINGS = [
    "(node:123) Warning: hello",
    "(node:123) [DEP0040] DeprecationWarning: old api",
    "(node:123) ExperimentalWarning: SQLite is experimental",
    "(Use `node --trace-warnings ...` to show where the warning was created)",
]


def _receipt(status: int) -> str:
    return '{"clawEvalStatus": ' + str(status) + '}'


def _raw_text(text: str, status: int | None = None) -> str:
    if status is None:
        suffix = "isError: false"
    else:
        suffix = f"structuredContent: {{ clawEvalStatus: {status} }}, isError: true"
    return (
        "{\n  content: [\n    {\n      type: 'text',\n"
        f"      text: '{text}'\n"
        "    }\n  ],\n  "
        + suffix
        + "\n}\n"
    )


def test_plain_node_warning_is_trimmed_from_edges() -> None:
    body = "\n".join([WARNINGS[0], WARNINGS[3], _receipt(404), WARNINGS[0], ""])
    lines, start, end = output_lines(body)
    assert lines[start:end] == [_receipt(404)]
    assert start > 0
    assert end < len(lines)
    for index in range(start):
        assert WARNINGS[0] in lines[index] or WARNINGS[3] in lines[index]


def test_every_node_warning_kind_is_trimmed_at_both_edges() -> None:
    for warning in WARNINGS:
        body = "\n".join([warning, _receipt(503), warning])
        lines, start, end = output_lines(body)
        assert lines[start:end] == [_receipt(503)]
        assert all(warning in line for line in lines[:start])
        assert all(warning in line for line in lines[end:])


def test_plain_node_warning_preserves_bridge_error_status() -> None:
    body = "\n".join([WARNINGS[0], _receipt(404), WARNINGS[3]])
    assert bridge_error_status(body) == 404
    lines, start, end = output_lines(body)
    assert "\n".join(lines[start:end]) == _receipt(404)


def test_plain_node_warning_preserves_raw_failure_status() -> None:
    body = "\n".join([WARNINGS[0], _raw_text("boom", 503), WARNINGS[3]])
    assert bridge_error_status(body) == 503
    assert unwrap_raw_mcporter(body) is None


def test_plain_node_warning_preserves_raw_success_text() -> None:
    body = "\n".join([WARNINGS[0], _raw_text("hello"), WARNINGS[3]])
    assert unwrap_raw_mcporter(body) == "hello"
    assert bridge_error_status(body) is None


def test_non_warning_lines_are_not_trimmed() -> None:
    lines, start, end = output_lines("first\nWarning: not a node line\nlast")
    assert lines[start:end] == ["first", "Warning: not a node line", "last"]
    assert (start, end) == (0, 3)
    for line in lines[start:end]:
        assert "Warning" in line or line in {"first", "last"}


def test_crlf_warning_diagnostics_are_trimmed() -> None:
    body = "\r\n".join([WARNINGS[1], _receipt(429), WARNINGS[3]])
    lines, start, end = output_lines(body)
    assert lines[start:end] == [_receipt(429)]
    for line in lines[start:end]:
        assert line.endswith("}")
