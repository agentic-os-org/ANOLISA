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

"""Truncated ``preds.json`` recovery tests for ``RunOutputStore``.

``write_prediction`` rewrote ``preds.json`` in place and re-parsed it with
``json.loads`` on the next call. A run interrupted mid-write leaves a truncated
or empty file, and every later prediction then raised ``JSONDecodeError``, so a
resumed batch could never write another prediction. A file that is valid JSON
but not an object failed the same way, one step later, on item assignment.
"""

import json
import sys
from io import StringIO
from pathlib import Path
from typing import TextIO
from unittest.mock import patch

import pytest

from swe_runner.common.models import Prediction
from swe_runner.run.io.output_store import RunOutputStore, RunResumeError, _read_predictions


def _prediction(instance_id: str, patch: str = "diff") -> Prediction:
    return Prediction(instance_id=instance_id, model_name_or_path="test", model_patch=patch)


@pytest.fixture
def store(tmp_path):
    return RunOutputStore(tmp_path / "run")


class TestTruncatedPredictionsFile:
    """Red on main: the next prediction raises instead of being written."""

    @pytest.mark.parametrize("content", ["", '{"django__django-1": ', "null", "[1, 2]"])
    def test_unreadable_preds_file_is_rebuilt(self, store, content):
        store.output_dir.mkdir(parents=True)
        store.predictions_path.write_text(content, encoding="utf-8")

        store.write_prediction(_prediction("django__django-2"))

        written = json.loads(store.predictions_path.read_text(encoding="utf-8"))
        assert list(written) == ["django__django-2"]

    def test_existing_entries_are_kept(self, store):
        store.write_prediction(_prediction("django__django-1"))
        store.write_prediction(_prediction("django__django-2"))

        written = json.loads(store.predictions_path.read_text(encoding="utf-8"))
        assert sorted(written) == ["django__django-1", "django__django-2"]

    def test_one_prediction_replaces_its_own_entry(self, store):
        store.write_prediction(_prediction("django__django-1", "old"))
        store.write_prediction(_prediction("django__django-1", "new"))

        written = json.loads(store.predictions_path.read_text(encoding="utf-8"))
        assert written["django__django-1"]["model_patch"] == "new"

    def test_no_temporary_file_is_left_behind(self, store):
        store.write_prediction(_prediction("django__django-1"))

        assert [path.name for path in store.output_dir.iterdir()] == ["preds.json"]


def test_array_predictions_survive_append_replacement_and_removal(store):
    store.output_dir.mkdir()
    first = {**_prediction("A").model_dump(), "details": {"label": "原始记录"}}
    second = _prediction("B").model_dump()
    store.predictions_path.write_text(json.dumps([first, second]), encoding="utf-8-sig")
    original = store.predictions_path.read_bytes()
    assert store.check_resume("test") == set()
    assert store.predictions_path.read_bytes() == original

    store.write_prediction(_prediction("C"))
    assert store._load_predictions() == {"A": first, "B": second, "C": _prediction("C").model_dump()}
    store.write_prediction(_prediction("B", "replacement"))
    store._remove_prediction("C")
    assert store._load_predictions() == {"A": first, "B": _prediction("B", "replacement").model_dump()}


@pytest.mark.parametrize(
    "document",
    [
        '[{"instance_id":"A"},{"instance_id":"A"}]',
        '[{"instance_id":"A","instance_id":"B"}]',
        '[{"instance_id":"A"},null]',
        '[{"instance_id":"A"},{"model_patch":"orphan"}]',
        '[{"instance_id":"A"},{"instance_id":"  "}]',
        '{"A":{"instance_id":"B","model_patch":"other"}}',
    ],
)
def test_unidentified_or_conflicting_patches_stop_all_writes(store, document):
    store.output_dir.mkdir()
    original = document.encode("utf-8")
    store.predictions_path.write_bytes(original)
    with pytest.raises(RunResumeError, match="preds.json"):
        store.check_resume("test")
    with pytest.raises(RunResumeError, match="preds.json"):
        store.write_prediction(_prediction("C"))
    with pytest.raises(RunResumeError, match="preds.json"):
        store._remove_prediction("A")
    assert store.predictions_path.read_bytes() == original


def test_large_prediction_update_does_not_materialize_the_encoded_batch(store):
    # Escapes make the wire representation much larger than the decoded values.
    rows = {str(i): _prediction(str(i), "树" * 8192 + '\n  },\n  "').model_dump() for i in range(32)}
    store.output_dir.mkdir(parents=True)
    store.predictions_path.write_text(json.dumps(rows, indent=2), encoding="utf-8-sig")

    class BoundedReader(StringIO):
        def read(self, size: int = -1, /) -> str:
            assert 0 < size <= 256 * 1024, "requested the entire predictions file"
            return super().read(size)

    assert _read_predictions(BoundedReader(json.dumps(rows))) == rows

    new = _prediction("second", "new patch")
    with (
        patch.object(Path, "read_text", side_effect=AssertionError("read entire file")),
        patch.object(json, "dumps", side_effect=AssertionError("encoded entire file")),
    ):
        store.write_prediction(new)
        store._remove_prediction("7")

    rows["second"] = new.model_dump()
    del rows["7"]
    assert store.predictions_path.read_text(encoding="utf-8") == json.dumps(rows, indent=2)


@pytest.mark.parametrize("indent", [None, 1, 2, 4])
def test_prediction_update_preserves_nonstandard_layouts_and_nested_values(store, indent):
    rows = {'a"b': {"other": [{"x": 1}, {"y": 2}]}, "b": {}, "c": None}
    store.output_dir.mkdir(parents=True)
    store.predictions_path.write_text(json.dumps(rows, indent=indent), encoding="utf-8")
    store.write_prediction(_prediction("next"))
    assert store._load_predictions() == {**rows, "next": _prediction("next").model_dump()}


@pytest.mark.parametrize(
    "document",
    [
        r'{"case":{"model_patch":"one"},"\u0063ase":{"model_patch":"two"}}',
        '{"case":{"model_patch":"one","model_patch":"two"}}',
        '{"case":{"metadata":[{"key":1,"key":2}]}}',
    ],
)
def test_prediction_update_preserves_ambiguous_map(store, document: str) -> None:
    store.output_dir.mkdir()
    original = document.encode("utf-8-sig")
    store.predictions_path.write_bytes(original)

    with pytest.raises(RunResumeError, match="preds.json.*duplicate"):
        store.write_prediction(_prediction("next"))

    assert store.predictions_path.read_bytes() == original
    assert list(store.output_dir.iterdir()) == [store.predictions_path]


@pytest.mark.parametrize("kind", ["integer", "nesting"])
def test_decoder_limit_preserves_completed_predictions(store, kind):
    if kind == "integer":
        limit = sys.get_int_max_str_digits()
        if not limit or limit > 100_000:
            pytest.skip("no bounded integer limit to exercise")
        value = "1" * (limit + 1)
    else:
        value = "[0]"
    store.output_dir.mkdir()
    original = ('{"old":{"model_patch":"diff"},"extra":{"value":' + value + "}}").encode()
    store.predictions_path.write_bytes(original)

    with pytest.raises(RunResumeError, match="preds.json.*limit"):
        if kind == "nesting":
            with patch.object(json.JSONDecoder, "raw_decode", side_effect=RecursionError):
                store.write_prediction(_prediction("next"))
        else:
            store.write_prediction(_prediction("next"))
    assert store.predictions_path.read_bytes() == original


def test_duplicate_key_crossing_the_read_boundary_is_not_a_new_instance() -> None:
    prefix = '{"case":{},'
    padding = " " * (64 * 1024 - len(prefix) - 4)
    with pytest.raises(RunResumeError, match="duplicate"):
        _read_predictions(StringIO(prefix + padding + r'"\u0063ase":{}}'))


@pytest.mark.parametrize("tail", ["", "}", '  "broken": {', '  "old": {', '  "x": {}\n} trailing'])
def test_truncated_prediction_suffix_does_not_publish_a_partial_map(store, tail):
    store.output_dir.mkdir(parents=True)
    text = '{\n  "old": {\n    "model_patch": "abc"\n  },\n'
    store.predictions_path.write_text(text + tail, encoding="utf-8")
    store.write_prediction(_prediction("new"))
    assert store._load_predictions() == {"new": _prediction("new").model_dump()}


@pytest.mark.parametrize("token", ["-0.125e+4", r'"a\"b\u1234"', '{"key": [1, 2, true]}'])
def test_prediction_tokens_across_read_boundaries(token):
    for split in range(1, len(token)):
        prefix = '{"case":'
        padding = " " * (64 * 1024 - len(prefix) - split)
        document = prefix + padding + token + ', "other": null}'
        assert _read_predictions(StringIO(document)) == json.loads(document)


@pytest.mark.parametrize("as_array", [False, True])
def test_resume_releases_patch_bodies_between_records(store: RunOutputStore, as_array: bool) -> None:
    rows = {str(i): _prediction(str(i), "x" * 32768).model_dump() for i in range(32)}
    document = json.dumps(list(rows.values()) if as_array else rows)
    store.output_dir.mkdir(parents=True)
    store.predictions_path.write_text(document, encoding="utf-8")

    class BoundedReader(StringIO):
        def read(self, size: int = -1, /) -> str:
            assert 0 < size <= 256 * 1024, "buffered the prediction batch"
            return super().read(size)

    def observe(source: TextIO, **kwargs: bool) -> dict[str, object]:
        result = _read_predictions(BoundedReader(source.read()), **kwargs)
        assert set(result) == set(rows)
        for key, row in result.items():
            assert set(row) == {"instance_id", "model_name_or_path"}
            assert row["instance_id"] == key
        return result

    with patch("swe_runner.run.io.output_store._read_predictions", observe):
        assert store.check_resume("test") == set()
    assert store._load_predictions() == rows


@pytest.mark.parametrize("as_array", [False, True])
def test_resume_checks_the_last_agent_after_large_patches(store: RunOutputStore, as_array: bool) -> None:
    rows = {str(i): _prediction(str(i), "x" * 70000).model_dump() for i in range(4)}
    rows["3"]["model_name_or_path"] = "other"
    document = json.dumps(list(rows.values()) if as_array else rows).encode()
    store.output_dir.mkdir(parents=True)
    store.predictions_path.write_bytes(document)
    with pytest.raises(RunResumeError, match="records agent 'other'"):
        store.check_resume("test")
    assert store.predictions_path.read_bytes() == document


@pytest.mark.parametrize(
    ("suffix", "message"),
    [
        ('{"instance_id":"a"}]', "duplicate instance_id"),
        ('{"instance_id":"b","extra":{"x":1,"x":2}}]', "duplicate keys"),
        ('{"instance_id":"b","extra":0.1234567890123456789}]', "precision"),
        ('{"instance_id":"b","extra":1e400}]', "non-finite"),
        ("false]", "item 2"),
    ],
)
def test_resume_validates_discarded_fields_before_checking_agents(
    store: RunOutputStore, suffix: str, message: str
) -> None:
    store.output_dir.mkdir(parents=True)
    data = '[{"instance_id":"a","model_name_or_path":"other"},' + suffix
    store.predictions_path.write_text(data, encoding="utf-8")
    with pytest.raises(RunResumeError, match=message):
        store.check_resume("test")


def test_incomplete_array_still_uses_prediction_recovery(store: RunOutputStore) -> None:
    store.output_dir.mkdir(parents=True)
    store.predictions_path.write_text('[{"instance_id":"a","extra":1e400},', encoding="utf-8")
    assert store.check_resume("test") == set()
