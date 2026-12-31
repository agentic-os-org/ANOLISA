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

"""The streaming JSON reader stops early on bad syntax and keeps positions."""

import json

import pytest

from swe_runner.common.dataset_json import (
    JSONInputError,
    iter_dataset_json,
    iter_json_entries,
    unique_fields,
)


def entries(chunks, *, dataset=False):
    return iter_json_entries(iter(chunks), JSONInputError("too deep"), unique_fields, dataset=dataset)


def guarded(*chunks):
    yield from chunks
    raise AssertionError("read beyond the supplied chunks")


def chunkings(text):
    yield [text]
    for index in range(len(text) + 1):
        yield [text[:index], "", text[index:]]
    for width in (1, 2, 3):
        yield [text[i : i + width] for i in range(0, len(text), width)]


def check_position(error, text, pos):
    line = text.count("\n", 0, pos) + 1
    column = pos - text.rfind("\n", 0, pos)
    assert (error.lineno, error.colno, error.pos) == (line, column, pos)


def test_empty_chunks_do_not_truncate_or_hide_extra_data():
    assert list(entries(["", " ", "[", "", "1", "", "2", "]", ""])) == [(None, 12)]
    with pytest.raises(json.JSONDecodeError, match="Extra data") as caught:
        list(entries(["[]", "", " \n", "", "{}"]))
    check_position(caught.value, "[] \n{}", 4)


@pytest.mark.parametrize("text", ["false", "null", '""', '"x"', "0"])
def test_predictions_require_a_map_or_list(text):
    expected = (
        "Predictions must be a JSON object keyed by instance_id or a "
        f"list of prediction records, got {type(json.loads(text)).__name__}"
    )
    with pytest.raises(ValueError) as caught:
        list(entries(iter(text)))
    assert str(caught.value) == expected


@pytest.mark.parametrize("text", ["{}", ' \r\n {"x":1} ', "null", '"data"'])
def test_dataset_requires_an_array_across_chunks(text):
    for chunks in chunkings(text):
        with pytest.raises(ValueError, match="^Expected a JSON array of dataset rows$"):
            list(entries(chunks, dataset=True))


@pytest.mark.parametrize("row", ["null", "false", "[]", "3.5e-1", '"x"'])
def test_jsonl_rejects_non_object_rows_with_the_source_row(tmp_path, row):
    path = tmp_path / "rows.jsonl"
    path.write_bytes(("{}\u2028" + row + "\n").encode())
    it = iter_dataset_json(path)
    assert next(it) == {}
    with pytest.raises(ValueError) as caught:
        list(it)
    assert str(caught.value) == f"Expected an object in {path} at row 2"


@pytest.mark.parametrize("separator", ["\r\n", "\n", "\r", "\u2028", "\u2029", "\x85"])
def test_jsonl_errors_report_document_coordinates(tmp_path, separator):
    first = '{"instance_id":"a"}'
    path = tmp_path / "rows.jsonl"
    path.write_bytes((first + separator + '{"x":}' + separator).encode())
    with pytest.raises(json.JSONDecodeError) as caught:
        list(iter_dataset_json(path))
    expected = len(first) + len(separator) + 5
    assert (caught.value.lineno, caught.value.colno, caught.value.pos) == (2, 6, expected)


def test_non_array_dataset_object_is_parsed_across_chunks(tmp_path):
    path = tmp_path / "rows.json"
    path.write_bytes(('{"a":"' + "x" * 70000 + '"}').encode())
    with pytest.raises(ValueError, match="^Expected a JSON array of dataset rows$"):
        list(iter_dataset_json(path))


@pytest.mark.parametrize(
    "chunks, expected",
    [
        (['[{"id":1', "},"], (None, {"id": 1})),
        (['{"longkey', '":1,'], ("longkey", 1)),
        (["[-123.4e", "+", "1,"], (None, -1234.0)),
    ],
)
def test_short_reads_stop_at_the_member_boundary(chunks, expected):
    assert next(entries(guarded(*chunks))) == expected


@pytest.mark.parametrize("chunk", ['[{"x":!', '[{"a":1,}', "[trux", '[{"x":1.2.3'])
def test_definite_syntax_errors_do_not_drain_the_stream(chunk):
    with pytest.raises(json.JSONDecodeError):
        list(entries(guarded(chunk)))


def test_broken_first_row_does_not_read_the_rest_of_the_file(tmp_path):
    path = tmp_path / "rows.json"
    path.write_bytes(b'[{"x":!},' + b'{"a":1},' * 20000 + b"{}]")
    updates = []
    with pytest.raises(json.JSONDecodeError) as caught:
        next(iter_dataset_json(path, update=updates.append))
    assert caught.value.pos == 6
    assert [len(block) for block in updates] == [65536]


def test_nested_closers_do_not_retry_from_the_start():
    calls = 0

    def count_objects(pairs):
        nonlocal calls
        calls += 1
        return unique_fields(pairs)

    row = {"nested": [{"text": '}"\\[]'}] * 1000}
    text = "[" + json.dumps(row)
    it = iter_json_entries(guarded(*text), ValueError("deep"), count_objects)
    assert next(it) == (None, row)
    assert calls < 5 * len(row["nested"])


@pytest.mark.parametrize("suffix", [".0", "e-4500"])
@pytest.mark.parametrize("prefix, closing", [("[", "]"), ('[{"n":', "}]")])
def test_float_prefix_can_exceed_the_integer_digit_limit(prefix, closing, suffix):
    digits = "1" + "0" * 4500
    text = prefix + digits + suffix + closing
    for extra in range(len(suffix) + 1):
        split = len(prefix) + len(digits) + extra
        assert list(entries([text[:split], text[split:]])) == [(None, json.loads(text)[0])]


@pytest.mark.parametrize(
    "text, dataset, message, at",
    [
        ('[{"id":"\U0001f680"}\n  !]', True, "Expected a comma between entries", "!"),
        ("[nullx]", True, "Expected a row delimiter", "x"),
        ('{"a":0,\n "b": {"n":1.2e+}}', False, "Expecting ',' delimiter", "e"),
    ],
)
def test_syntax_coordinates_across_chunk_splits(text, dataset, message, at):
    pos = text.index(at)
    for chunks in chunkings(text):
        with pytest.raises(json.JSONDecodeError) as caught:
            list(entries(chunks, dataset=dataset))
        assert caught.value.msg == message
        check_position(caught.value, text, pos)


def test_duplicate_map_key_does_not_hide_truncated_value():
    with pytest.raises(json.JSONDecodeError):
        list(entries(['{"A":null,"A":']))
    with pytest.raises(ValueError, match="^Duplicate JSON key 'skip' in predictions$"):
        list(entries(['{"skip":null,"keep":1,"\\u0073kip":2}']))


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
def test_update_callback_receives_exact_file_bytes(tmp_path, suffix):
    rows = [{"instance_id": "a", "text": '雪"\\},[' * 1000}, {"instance_id": "b"}]
    data = json.dumps(rows, ensure_ascii=False) if suffix == ".json" else (
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"
    )
    raw = data.encode()
    path = tmp_path / ("rows" + suffix)
    path.write_bytes(raw)
    seen = []
    assert list(iter_dataset_json(path, update=seen.append)) == rows
    assert b"".join(seen) == raw
