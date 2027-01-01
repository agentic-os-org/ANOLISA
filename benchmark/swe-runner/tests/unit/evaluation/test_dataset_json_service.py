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

"""Streaming dataset checks through the evaluation service keep diagnostics."""

import hashlib
import json

import pytest

from swe_runner.evaluation import _load_normalized_predictions, service


@pytest.mark.parametrize(
    "suffix, data",
    [
        (".json", '\ufeff[{"instance_id":"case-1"}]'),
        (".jsonl", '\ufeff{"instance_id":"case-1"}\n'),
        (".jsonl", '{"instance_id":"case-1"}\n\n'),
        (".jsonl", ' \t\r\n{"instance_id":"case-1"}\r\n'),
        (".jsonl", '{"instance_id":"case-1","problem_statement":"start\u2028end"}\n'),
    ],
)
def test_unreadable_dataset_keeps_the_bom_diagnostic(tmp_path, suffix, data):
    source = tmp_path / ("tasks" + suffix)
    source.write_bytes(data.encode("utf-8"))
    with pytest.raises(service.PredictionInputError, match="BOM") as caught:
        list(service._local_instance_ids(source))
    assert isinstance(caught.value.__cause__, json.JSONDecodeError)


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
def test_non_object_dataset_row_uses_the_row_diagnostic(tmp_path, suffix):
    source = tmp_path / ("tasks" + suffix)
    text = '[{"instance_id":"first"},null]' if suffix == ".json" else '{"instance_id":"first"}\nnull\n'
    source.write_text(text, encoding="utf-8")
    with pytest.raises(service.PredictionInputError, match="Cannot read instance IDs") as caught:
        list(service._local_instance_ids(source))
    if suffix == ".jsonl":
        assert "Expected an object in" in str(caught.value.__cause__)


@pytest.mark.parametrize("tail", [",]", "] []", '{"instance_id":"other"}]', ",null]", ","])
def test_selected_ids_validate_array_tails(tmp_path, tail):
    source = tmp_path / "tasks.json"
    source.write_text('[{"instance_id":"selected"}' + " " * 70000 + tail, encoding="utf-8")
    with pytest.raises(service.PredictionInputError):
        service._check_selected_ids(service._local_instance_ids(source), {"selected"})


@pytest.mark.parametrize("suffix", [".json", ".jsonl"])
def test_local_instance_ids_digest_and_early_yield(tmp_path, suffix):
    rows = [{"instance_id": f"id{index}", "text": '雪"\\' * 10000} for index in range(5)]
    data = json.dumps(rows, ensure_ascii=False) if suffix == ".json" else (
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"
    )
    raw = data.encode()
    source = tmp_path / ("tasks" + suffix)
    source.write_bytes(raw)
    seen = []
    ids = service._local_instance_ids(source, update=seen.append)
    assert next(ids) == "id0"
    assert sum(len(chunk) for chunk in seen) < len(raw)
    assert list(ids) == ["id1", "id2", "id3", "id4"]
    assert hashlib.sha256(b"".join(seen)).hexdigest() == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("raw", ["null", "false", "0", '""'])
def test_predictions_reject_top_level_scalars(tmp_path, raw):
    source = tmp_path / "preds.json"
    source.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match="Predictions must be a JSON object"):
        _load_normalized_predictions(source)
