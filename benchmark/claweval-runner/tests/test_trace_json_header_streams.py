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

"""Stream and encoding edge cases for trace JSON header parsing."""

from __future__ import annotations

import io

import pytest

from ce_runner.trace_json import parse_trace_event, read_trace_header

BOM = b"\xef\xbb\xbf"


class TestBomAndWhitespace:
    def test_bom_before_trace_start_is_removed(self) -> None:
        handle = io.BytesIO(BOM + b'{"type":"trace_start","trace_id":"trial-1"}\n')

        assert read_trace_header(handle) == ("trial-1", True)

    def test_blank_lines_before_header_are_skipped(self) -> None:
        handle = io.BytesIO(b"\n  \r\n\t\n" + b'{"type":"trace_start","trace_id":"trial-2"}\n')

        assert read_trace_header(handle) == ("trial-2", True)

    def test_double_bom_is_not_silently_stripped(self) -> None:
        handle = io.BytesIO(BOM + BOM + b'{"type":"trace_start","trace_id":"trial-3"}\n')

        assert read_trace_header(handle) == (None, False)

    def test_blank_bom_only_line_is_not_a_header(self) -> None:
        handle = io.BytesIO(BOM + b"\n")

        assert read_trace_header(handle) == (None, False)

    def test_crlf_terminated_header_is_accepted(self) -> None:
        handle = io.BytesIO(b'{"type":"trace_start","trace_id":"trial-4"}\r\n')

        assert read_trace_header(handle) == ("trial-4", True)

    def test_header_with_surrounding_json_whitespace_is_accepted(self) -> None:
        handle = io.BytesIO(b'  \t {"type":"trace_start","trace_id":"trial-5"}  \n')

        assert read_trace_header(handle) == ("trial-5", True)


class TestMalformedAndNonStartHeaders:
    @pytest.mark.parametrize(
        "data",
        [
            b"",
            b"\n\n",
            BOM,
            b"{oops\n",
            b"[1,2]\n",
            b'"just a string"\n',
            b"true\n",
            b"null\n",
            b"42\n",
            b'{"type":"trace_end","trace_id":"trial-5"}\n',
            b'{"trace_id":"trial-6"}\n',
            b'{"type":"trace_start","trace_id":"trial-7"}\xff\n',
        ],
    )
    def test_malformed_or_non_start_first_record_returns_none_false(self, data: bytes) -> None:
        assert read_trace_header(io.BytesIO(data)) == (None, False)

    @pytest.mark.parametrize(
        "line",
        [
            b'{"type":"trace_start","trace_id":"t1","score":NaN}\n',
            b'{"type":"trace_start","trace_id":"t1","score":Infinity}\n',
            b'{"type":"trace_start","trace_id":"t1","score":-Infinity}\n',
        ],
    )
    def test_non_finite_constants_are_rejected(self, line: bytes) -> None:
        assert parse_trace_event(line) is None

    def test_utf8_errors_are_rejected_without_raising(self) -> None:
        assert parse_trace_event(b'{"type":"trace_start","trace_id":"\xff"}\n') is None

    def test_decoder_recursion_error_is_handled_without_raising(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fail_recursion(*args: object, **kwargs: object) -> object:
            raise RecursionError("too deep")

        monkeypatch.setattr("ce_runner.trace_json.json.loads", fail_recursion)

        assert parse_trace_event(b'{"type":"trace_start","trace_id":"t1"}') is None

    def test_trailing_garbage_after_object_is_rejected(self) -> None:
        assert parse_trace_event(b'{"type":"trace_start","trace_id":"t1"} trailing\n') is None


class TestValidEventPayloads:
    def test_header_returns_only_first_record_identity(self) -> None:
        data = (
            b'{"type":"trace_start","trace_id":"trial-8"}\n'
            b'{"type":"trace_end","input_tokens":5}\n'
        )
        handle = io.BytesIO(data)

        assert read_trace_header(handle) == ("trial-8", True)

    def test_parse_trace_event_keeps_regular_event_fields(self) -> None:
        event = parse_trace_event(b'{"type":"trace_end","input_tokens":5,"passed":true}\n')

        assert event == {"type": "trace_end", "input_tokens": 5, "passed": True}

    def test_bom_followed_by_whitespace_and_header_is_accepted(self) -> None:
        handle = io.BytesIO(BOM + b'  {"type":"trace_start","trace_id":"trial-bom"}  \n')

        assert read_trace_header(handle) == ("trial-bom", True)

    def test_escaped_backslash_in_trace_id_is_decoded_verbatim(self) -> None:
        line = b'{"type":"trace_start","trace_id":"a\\\\b"}\n'

        assert read_trace_header(io.BytesIO(line)) == ("a\\b", True)

    def test_escaped_nul_in_trace_id_is_rejected(self) -> None:
        line = b'{"type":"trace_start","trace_id":"a\\u0000b"}\n'

        assert read_trace_header(io.BytesIO(line)) == (None, False)

    def test_whitespace_only_line_is_not_an_event(self) -> None:
        assert parse_trace_event(b"   \t\r\n") is None

    def test_parse_trace_event_accepts_empty_object(self) -> None:
        assert parse_trace_event(b"{}\n") == {}

    def test_header_type_must_be_exact_trace_start_string(self) -> None:
        for type_value in ('"Trace_Start"', '" trace_start"', "1", "null"):
            line = ('{"type":' + type_value + ',"trace_id":"t1"}\n').encode("utf-8")
            assert read_trace_header(io.BytesIO(line)) == (None, False)

    def test_long_trace_id_is_accepted_without_truncation(self) -> None:
        value = "trial-" + "x" * 500
        payload = ('{"type":"trace_start","trace_id":"' + value + '"}\n').encode("utf-8")

        assert read_trace_header(io.BytesIO(payload)) == (value, True)

    def test_whitespace_only_prefix_before_malformed_header_is_rejected(self) -> None:
        handle = io.BytesIO(b"\n  \n" + b"{oops\n")

        assert read_trace_header(handle) == (None, False)

    def test_utf16_encoded_header_is_rejected(self) -> None:
        payload = '{"type":"trace_start","trace_id":"t1"}\n'.encode("utf-16")

        assert parse_trace_event(payload) is None

    def test_top_level_array_with_duplicate_nested_fields_is_rejected(self) -> None:
        line = b'[{"type":"trace_start","trace_id":"t1","a":1,"a":2}]\n'

        assert parse_trace_event(line) is None

    def test_parse_trace_event_accepts_nested_arrays_and_booleans(self) -> None:
        line = b'{"type":"trace_end","passed":false,"items":[{"ok":true},null,3]}\n'

        assert parse_trace_event(line) == {
            "type": "trace_end",
            "passed": False,
            "items": [{"ok": True}, None, 3],
        }
