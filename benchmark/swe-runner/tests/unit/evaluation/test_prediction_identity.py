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

"""Only predictions with an unambiguous task identity reach SWE-bench."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from swe_runner.cli import app
from swe_runner.evaluation import _load_normalized_predictions

FIRST = {"instance_id": "A", "model_name_or_path": "fixture", "model_patch": "first"}
RETRY = {**FIRST, "model_patch": "retry"}
SECOND = {**FIRST, "instance_id": "B", "model_patch": "second"}


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (json.dumps({"A": SECOND, "B": FIRST}), "instance_id"),
        (json.dumps({"A": FIRST, "B": RETRY}), "instance_id"),
        (json.dumps({"A": {"model_patch": "missing ID"}}), "instance_id"),
        (r'{"A":{"instance_id":"A","model_patch":"x"},"\u0041":null}', "Duplicate"),
        (r'{"A":{"instance_id":"B","instance_id":"A","model_patch":"x"}}', "Duplicate"),
    ],
)
def test_ambiguous_prediction_identity_is_rejected(tmp_path: Path, raw: str, error: str) -> None:
    path = tmp_path / "preds.json"
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match=error):
        _load_normalized_predictions(path)


@pytest.mark.parametrize("suffix", ["json", "jsonl"])
@pytest.mark.parametrize("reverse", [False, True])
def test_one_nonempty_patch_per_task_independent_of_row_order(tmp_path: Path, suffix: str, reverse: bool) -> None:
    path = tmp_path / f"preds.{suffix}"

    def write_rows(rows: list[dict]) -> None:
        if reverse:
            rows.reverse()
        raw = json.dumps(rows) if suffix == "json" else "\n".join(json.dumps(row) for row in rows)
        path.write_text(raw, encoding="utf-8")

    write_rows([FIRST, SECOND, RETRY])
    with pytest.raises(ValueError, match="Duplicate.*A"):
        _load_normalized_predictions(path)

    for empty in ("", " \t\n", None):
        write_rows([FIRST, SECOND, {**RETRY, "model_patch": empty}])
        assert _load_normalized_predictions(path) == {"A": FIRST, "B": SECOND}


@pytest.mark.parametrize(
    ("suffix", "raw"),
    [
        ("json", r'{"\u4e2d\u6587": {"instance_id": "中文", "model_patch": "first"}}'),
        ("jsonl", '{"instance_id": "中文", "model_patch": "first"}'),
    ],
)
@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
def test_utf8_ids_survive_normalization(tmp_path: Path, suffix: str, raw: str, encoding: str) -> None:
    path = tmp_path / f"preds.{suffix}"
    path.write_text(raw, encoding=encoding)
    assert _load_normalized_predictions(path) == {"中文": {"instance_id": "中文", "model_patch": "first"}}


@pytest.mark.parametrize("suffix", ["json", "jsonl"])
def test_skipped_ids_do_not_hide_valid_or_duplicate_predictions(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"preds.{suffix}"
    rows = [FIRST, {**FIRST, "instance_id": ["A"]}, {**RETRY, "instance_id": " \t"}]
    for duplicate in (False, True):
        if duplicate:
            rows.append(RETRY)
        raw = json.dumps(rows) if suffix == "json" else "\n".join(map(json.dumps, rows))
        path.write_text(raw, encoding="utf-8-sig")
        if duplicate:
            with pytest.raises(ValueError, match="Duplicate.*A"):
                _load_normalized_predictions(path)
        else:
            assert _load_normalized_predictions(path) == {"A": FIRST}


@pytest.mark.parametrize(
    ("suffix", "positions"),
    [("json", "array item 2 and array item 5"), ("jsonl", "JSONL line 3 and JSONL line 7")],
)
def test_conflict_points_to_both_usable_records(tmp_path: Path, suffix: str, positions: str) -> None:
    source = tmp_path / f"preds.{suffix}"
    rows = [{**FIRST, "model_patch": ""}, FIRST, {}, SECOND, RETRY]
    if suffix == "jsonl":
        lines = list(map(json.dumps, rows))
        lines.insert(0, "")
        lines.insert(3, " ")
        raw = "\r\n".join(lines)
    else:
        raw = json.dumps(rows)
    source.write_bytes(raw.encode("utf-8-sig"))
    with pytest.raises(ValueError, match=f"Duplicate.*'A'.*{positions}"):
        _load_normalized_predictions(source)


def test_jsonl_duplicate_field_has_a_source_line(tmp_path: Path) -> None:
    source = tmp_path / "preds.jsonl"
    repeated = r'{"instance_id":"A","\u0069nstance_id":"B","model_patch":"patch"}'
    source.write_bytes(f"{json.dumps(FIRST)}\n\n{repeated}\n".encode())
    with pytest.raises(ValueError, match="JSONL line 3.*Duplicate JSON key 'instance_id'"):
        _load_normalized_predictions(source)


def test_jsonl_skips_retries_before_reading_a_malformed_tail(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    source = tmp_path / "preds.jsonl"
    empty = {**FIRST, "model_patch": None}
    source.write_text(json.dumps(empty) + "\n" + json.dumps(FIRST) + "\n{", encoding="utf-8-sig")
    with pytest.raises(json.JSONDecodeError, match="JSONL line 3 column 2") as error:
        _load_normalized_predictions(source)
    assert error.value.lineno == 3
    assert caplog.messages.count("EVAL_SKIP_EMPTY_PATCH instance=A") == 1


@pytest.mark.parametrize("suffix", ["json", "jsonl"])
def test_bad_patch_type_after_duplicate_keeps_its_diagnostic(tmp_path: Path, suffix: str) -> None:
    source = tmp_path / f"preds.{suffix}"
    rows = [FIRST, RETRY, {**SECOND, "model_patch": 1}]
    raw = json.dumps(rows) if suffix == "json" else "\r\n".join(map(json.dumps, rows))
    source.write_bytes(raw.encode("utf-8"))
    position = "array item 3" if suffix == "json" else "JSONL line 3"
    with pytest.raises(ValueError, match=f"string or null model_patch for 'B' at {position}"):
        _load_normalized_predictions(source)


@pytest.mark.parametrize("suffix", ["json", "jsonl"])
@pytest.mark.parametrize("number", ["1e400", "NaN", "-Infinity"])
def test_nonfinite_metadata_keeps_previous_snapshot(tmp_path: Path, suffix: str, number: str) -> None:
    source = tmp_path / f"preds.{suffix}"
    row = json.dumps({**FIRST, "usage": {"cost": "value"}}).replace('"value"', number)
    source.write_text(f"[{row}]" if suffix == "json" else row, encoding="utf-8")
    latest = tmp_path / "evaluate" / "predictions.normalized.json"
    latest.parent.mkdir()
    latest.write_bytes(b"previous")
    with (
        patch("swe_runner.evaluation.service._check_local_dataset") as bind,
        patch("swe_runner.evaluation.service._dispatch_evaluation") as dispatch,
        patch("swe_runner.evaluation.service._ensure_docker_host_for_rootless_context"),
    ):
        result = CliRunner().invoke(app, ["evaluate", "--predictions", str(source), "--output", str(tmp_path)])
    assert result.exit_code == 1
    assert "finite" in result.output
    bind.assert_not_called()
    dispatch.assert_not_called()
    assert latest.read_bytes() == b"previous"
    assert not (latest.parent / "prediction-inputs").exists()


@pytest.mark.parametrize("key", ["A", "A[/]", "A:rocket:"])
def test_cli_rejects_swapped_ids_before_replacing_evaluation_input(tmp_path: Path, key: str) -> None:
    source = tmp_path / "preds.json"
    original = json.dumps({key: SECOND, "B": {**FIRST, "instance_id": key}}).encode()
    source.write_bytes(original)
    normalized = tmp_path / "evaluate" / "predictions.normalized.json"
    normalized.parent.mkdir()
    normalized.write_bytes(b"previous evaluation")

    with (
        patch("swe_runner.cli_commands.setup_logging"),
        patch("swe_runner.evaluation.service._install_swebench_rootless_copy_patch") as install,
        patch("swe_runner.evaluation.service._ensure_docker_host_for_rootless_context") as probe,
        patch("swe_runner.evaluation.service._save_normalized_predictions") as publish,
    ):
        result = CliRunner().invoke(app, ["evaluate", "--predictions", str(source), "--output", str(tmp_path)])

    assert result.exit_code == 1
    assert "instance_id" in result.output
    assert "Traceback" not in result.output
    install.assert_not_called()
    assert repr(key) in result.output
    probe.assert_not_called()
    publish.assert_not_called()
    assert not (normalized.parent / "prediction-inputs").exists()
    assert source.read_bytes() == original
    assert normalized.read_bytes() == b"previous evaluation"


@pytest.mark.parametrize("keyed", [False, True])
def test_prediction_document_short_reads(tmp_path: Path, keyed: bool) -> None:
    from io import StringIO

    class ShortReads(StringIO):
        def read(self, size: int = -1) -> str:
            assert 0 < size <= 65536
            return super().read(min(3, size))

    entry = {**FIRST, "model_patch": 'a"\\,]}' * 1000 + "雪", "extra": [True, {"cost": 1.2e-15}]}
    payload = {"skip": None, "A": entry} if keyed else [None, entry]
    path = tmp_path / "preds.json"
    path.touch()
    with patch.object(Path, "open", return_value=ShortReads(json.dumps(payload))):
        assert _load_normalized_predictions(path) == {"A": entry}


@pytest.mark.parametrize("raw", ['{"a":null,"\\u0061":0}', '[{"x":{"a":1,"a":2}}]'])
def test_duplicate_keys_in_skipped_predictions(tmp_path: Path, raw: str) -> None:
    path = tmp_path / "preds.json"
    path.write_text(raw)
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        _load_normalized_predictions(path)


@pytest.mark.parametrize("tail", [",]", "]x", " 0]", ",1e]", ",", ",true false]"])
def test_prediction_document_checks_tail(tmp_path: Path, tail: str) -> None:
    path = tmp_path / "preds.json"
    path.write_text("[" + json.dumps(FIRST) + "," + json.dumps({**SECOND, "model_patch": 1}) + tail)
    with pytest.raises(json.JSONDecodeError):
        _load_normalized_predictions(path)


@pytest.mark.parametrize("number", ["-12.34e-56", "12E+3", "0.1"])
def test_prediction_number_crosses_read_boundary(tmp_path: Path, number: str) -> None:
    path = tmp_path / "preds.json"
    for split in range(1, len(number)):
        path.write_text("[" + " " * (65535 - split) + number + "," + json.dumps(FIRST) + "]")
        assert _load_normalized_predictions(path) == {"A": FIRST}


@pytest.mark.parametrize("prefix", [" " * 131072, "\n" * 65536 + " ", " " * 65525])
def test_prediction_error_position_survives_refills(tmp_path: Path, prefix: str) -> None:
    path = tmp_path / "preds.json"
    raw = "[" + prefix + json.dumps(FIRST) + ',{"id":"' + "x" * 70000 + '",}]'
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(json.JSONDecodeError) as reference:
        json.loads(raw)
    with pytest.raises(json.JSONDecodeError) as caught:
        _load_normalized_predictions(path)
    assert caught.value.pos == reference.value.pos
    assert caught.value.lineno == reference.value.lineno
    assert caught.value.colno == reference.value.colno


def test_duplicate_key_does_not_hide_truncated_value(tmp_path: Path) -> None:
    path = tmp_path / "preds.json"
    path.write_text('{"A":null,"A":')
    with pytest.raises(json.JSONDecodeError):
        _load_normalized_predictions(path)
