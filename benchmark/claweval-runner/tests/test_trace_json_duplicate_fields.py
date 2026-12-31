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

"""Duplicate-field and trace identity validation for trace JSON lines."""

from __future__ import annotations

import io
import json

import pytest

from ce_runner.trace_json import parse_trace_event, read_trace_header


def _header(trace_id: object) -> bytes:
    return (json.dumps({"type": "trace_start", "trace_id": trace_id}) + "\n").encode("utf-8")


class TestDuplicateFields:
    @pytest.mark.parametrize(
        "line",
        [
            b'{"type":"trace_start","type":"trace_end","trace_id":"t1"}',
            b'{"type":"trace_start","trace_id":"one","trace_id":"two"}',
            b'{"type":"trace_start","trace_id":"t1","score":1,"score":2}',
            b'{"type":"trace_start","trace_id":"t1","nested":{"a":1,"a":2}}',
            b'{"type":"trace_start","trace_id":"t1","items":[{"a":1,"a":2}]}',
            b'{"type":"trace_start","trace_id":"t1","a":1,"\\u0061":2}',
        ],
    )
    def test_duplicate_keys_are_rejected_at_any_depth(self, line: bytes) -> None:
        assert parse_trace_event(line) is None

    def test_distinct_keys_are_still_accepted(self) -> None:
        line = b'{"type":"trace_start","trace_id":"t1","nested":{"a":1,"b":2}}'

        event = parse_trace_event(line)

        assert event == {"type": "trace_start", "trace_id": "t1", "nested": {"a": 1, "b": 2}}

    def test_duplicate_header_type_does_not_bind_a_trace(self) -> None:
        handle = io.BytesIO(b'{"type":"trace_start","type":"trace_end","trace_id":"t1"}\n')

        assert read_trace_header(handle) == (None, False)

    def test_duplicate_header_trace_id_does_not_pick_last_value(self) -> None:
        handle = io.BytesIO(b'{"type":"trace_start","trace_id":"one","trace_id":"two"}\n')

        assert read_trace_header(handle) == (None, False)

    def test_duplicate_escaped_key_does_not_bind_a_trace(self) -> None:
        handle = io.BytesIO(b'{"type":"trace_start","trace_id":"one","tr\\u0061ce_id":"two"}\n')

        assert read_trace_header(handle) == (None, False)

    def test_bom_prefixed_duplicate_header_is_rejected(self) -> None:
        handle = io.BytesIO(b"\xef\xbb\xbf" + b'{"type":"trace_start","trace_id":"one","trace_id":"two"}\n')

        assert read_trace_header(handle) == (None, False)

    def test_duplicate_nested_field_rejects_header(self) -> None:
        line = b'{"type":"trace_start","trace_id":"t1","meta":{"a":1,"a":2}}\n'

        assert read_trace_header(io.BytesIO(line)) == (None, False)

    def test_non_finite_nested_header_value_is_rejected(self) -> None:
        line = b'{"type":"trace_start","trace_id":"t1","meta":{"score":NaN}}\n'

        assert read_trace_header(io.BytesIO(line)) == (None, False)

    def test_duplicate_later_line_does_not_affect_valid_header(self) -> None:
        data = (
            b'{"type":"trace_start","trace_id":"trial-7"}\n'
            b'{"type":"grading_result","passed":true,"passed":false}\n'
        )
        handle = io.BytesIO(data)

        assert read_trace_header(handle) == ("trial-7", True)


class TestTraceIdValidation:
    @pytest.mark.parametrize(
        "trace_id",
        [None, 0, 123, True, False, ["trial"], {"id": "trial"}, ""],
    )
    def test_non_string_or_empty_trace_ids_are_not_valid_headers(self, trace_id: object) -> None:
        assert read_trace_header(io.BytesIO(_header(trace_id))) == (None, False)

    @pytest.mark.parametrize("value", ["   ", "\t", "\n", "\r"])
    def test_blank_string_trace_ids_are_rejected(self, value: str) -> None:
        assert read_trace_header(io.BytesIO(_header(value))) == (None, False)

    @pytest.mark.parametrize(
        "value",
        ["bad\x00id", "bad\nid", "bad\rid", "bad\tid", "bad\x7fid", "bad\u0085id", "bad\x0bid"],
    )
    def test_control_characters_in_trace_id_are_rejected(self, value: str) -> None:
        assert read_trace_header(io.BytesIO(_header(value))) == (None, False)

    @pytest.mark.parametrize("value", ["trial-7", "  padded-trial  ", "trial_\u4e2d\u6587"])
    def test_usable_string_trace_ids_are_returned_unchanged(self, value: str) -> None:
        assert read_trace_header(io.BytesIO(_header(value))) == (value, True)

    def test_c0_and_c1_control_ranges_are_rejected_in_trace_id(self) -> None:
        rejected = 0
        for code in (*range(0x00, 0x20), *range(0x7F, 0xA0)):
            if read_trace_header(io.BytesIO(_header(f"bad{chr(code)}id"))) == (None, False):
                rejected += 1
        assert rejected == 0x20 + 0x21

    def test_batch_of_valid_trace_ids_round_trips_unchanged(self) -> None:
        values = ["trial-1", "  padded  ", "trial_\u4e2d\u6587", "trial-\U0001f680"]
        for value in values:
            assert read_trace_header(io.BytesIO(_header(value))) == (value, True)

    def test_missing_trace_id_is_not_a_valid_header(self) -> None:
        handle = io.BytesIO(b'{"type":"trace_start"}\n')

        assert read_trace_header(handle) == (None, False)

    def test_all_c1_control_characters_are_rejected_in_trace_id(self) -> None:
        rejected = 0
        for code in range(0x80, 0xA0):
            line = _header(f"bad{chr(code)}id")
            if read_trace_header(io.BytesIO(line)) == (None, False):
                rejected += 1
        assert rejected == 32

    @pytest.mark.parametrize("value", ["trial-emoji-\U0001f680", "trial-caf\u00e9", "trial-7"])
    def test_non_control_unicode_trace_ids_are_accepted(self, value: str) -> None:
        assert read_trace_header(io.BytesIO(_header(value))) == (value, True)

    def test_header_with_extra_fields_keeps_trace_identity(self) -> None:
        line = (
            b'{"type":"trace_start","trace_id":"trial-9",'
            b'"meta":{"attempt":1,"tags":["a","b"]}}\n'
        )

        assert read_trace_header(io.BytesIO(line)) == ("trial-9", True)

    def test_duplicate_key_with_escaped_quote_is_rejected(self) -> None:
        line = b'{"type":"trace_start","trace_id":"t1","a\\\"b":1,"a\\\"b":2}\n'

        assert parse_trace_event(line) is None
