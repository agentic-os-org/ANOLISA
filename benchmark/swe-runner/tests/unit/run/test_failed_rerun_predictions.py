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

"""The evaluator sees predictions from the latest saved attempt only."""

import errno
import json
from pathlib import Path
from typing import TextIO
from unittest.mock import patch

import pytest

from swe_runner.common.models import AgentResult, InstanceResult, Prediction, SWEInstance
from swe_runner.run.io.output_store import RunOutputStore


def _result(instance: SWEInstance, *, success: bool) -> InstanceResult:
    patch = "new patch" if success else None
    return InstanceResult(
        instance=instance,
        prediction=Prediction(instance_id=instance.instance_id, model_name_or_path="cosh", model_patch=patch)
        if patch
        else None,
        agent_result=AgentResult(raw_output="", patch=patch, success=success, duration_seconds=1),
        success=success,
    )


def test_failed_rerun_removes_its_previous_prediction(tmp_path: Path, sample_instance: SWEInstance) -> None:
    store = RunOutputStore(tmp_path)
    store.save_instance_result(_result(sample_instance, success=True))
    store.write_prediction(Prediction(instance_id="other", model_name_or_path="cosh", model_patch="keep patch"))

    store.save_instance_result(_result(sample_instance, success=False))

    predictions = json.loads(store.predictions_path.read_text(encoding="utf-8"))
    assert sample_instance.instance_id not in predictions
    assert predictions["other"]["model_patch"] == "keep patch"
    result = json.loads((store.results_dir / f"{sample_instance.instance_id}.json").read_text(encoding="utf-8"))
    assert result["success"] is False


def test_first_failed_attempt_does_not_create_predictions(tmp_path: Path, sample_instance: SWEInstance) -> None:
    store = RunOutputStore(tmp_path)

    store.save_instance_result(_result(sample_instance, success=False))

    assert not store.predictions_path.exists()


def test_failed_rerun_of_only_prediction_leaves_valid_empty_mapping(
    tmp_path: Path, sample_instance: SWEInstance
) -> None:
    store = RunOutputStore(tmp_path)
    store.save_instance_result(_result(sample_instance, success=True))

    store.save_instance_result(_result(sample_instance, success=False))
    store.save_instance_result(_result(sample_instance, success=False))

    assert json.loads(store.predictions_path.read_text(encoding="utf-8")) == {}


def test_missing_prediction_leaves_other_entries_unchanged(tmp_path: Path, sample_instance: SWEInstance) -> None:
    store = RunOutputStore(tmp_path)
    store.write_prediction(Prediction(instance_id="other", model_name_or_path="cosh", model_patch="keep patch"))
    before = store.predictions_path.read_bytes()
    modified_at = store.predictions_path.stat().st_mtime_ns

    store.save_instance_result(_result(sample_instance, success=False))

    assert store.predictions_path.read_bytes() == before
    assert store.predictions_path.stat().st_mtime_ns == modified_at


def test_interrupted_removal_preserves_other_predictions_on_retry(
    tmp_path: Path, sample_instance: SWEInstance, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RunOutputStore(tmp_path)
    other = sample_instance.model_copy(update={"instance_id": "other"})
    store.save_instance_result(_result(sample_instance, success=True))
    store.save_instance_result(_result(other, success=True))
    previous_predictions = store.predictions_path.read_bytes()
    result_path = store.results_dir / f"{sample_instance.instance_id}.json"
    previous_result = result_path.read_bytes()

    def interrupted_write(payload: object, stream: TextIO, *, indent: int) -> None:
        stream.write(json.dumps(payload, indent=indent)[:8])
        raise OSError(errno.ENOSPC, "simulated full output disk")

    failed = _result(sample_instance, success=False)
    with monkeypatch.context() as patch:
        patch.setattr(json, "dump", interrupted_write)
        with pytest.raises(OSError) as exc:
            store.save_instance_result(failed)
    assert exc.value.errno == errno.ENOSPC
    assert store.predictions_path.read_bytes() == previous_predictions
    assert result_path.read_bytes() == previous_result
    assert not list(tmp_path.glob("*.tmp"))

    store.save_instance_result(failed)
    predictions = json.loads(store.predictions_path.read_bytes())
    assert predictions == {"other": json.loads(previous_predictions)["other"]}
    assert store.load_attempted_instance_ids(successful_only=True) == {"other"}


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{}",
        b'{"django__django-12345": ',
        b"null",
        b'["django__django-12345"]',
        b"\xff",
    ],
    ids=["empty", "empty-object", "truncated", "null", "list", "invalid-utf8"],
)
def test_failed_attempt_is_saved_without_reusing_predictions_file(
    tmp_path: Path, sample_instance: SWEInstance, content: bytes
) -> None:
    store = RunOutputStore(tmp_path)
    store.predictions_path.write_bytes(content)

    store.save_instance_result(_result(sample_instance, success=False))

    result_path = store.results_dir / f"{sample_instance.instance_id}.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["instance_id"] == sample_instance.instance_id
    assert result["success"] is False
    assert store.load_attempted_instance_ids() == {sample_instance.instance_id}
    # There is no obsolete prediction to remove, so the file keeps its bytes.
    assert store.predictions_path.read_bytes() == content
    assert not (tmp_path / "preds.json.tmp").exists()


def test_malformed_predictions_file_is_rebuilt_by_later_successful_attempt(
    tmp_path: Path, sample_instance: SWEInstance
) -> None:
    store = RunOutputStore(tmp_path)
    store.predictions_path.write_text("null", encoding="utf-8")

    store.save_instance_result(_result(sample_instance, success=False))
    store.save_instance_result(_result(sample_instance, success=True))

    predictions = json.loads(store.predictions_path.read_text(encoding="utf-8"))
    assert list(predictions) == [sample_instance.instance_id]
    result = json.loads((store.results_dir / f"{sample_instance.instance_id}.json").read_text(encoding="utf-8"))
    assert result["success"] is True


def test_failed_attempt_still_surfaces_predictions_read_errors(tmp_path: Path, sample_instance: SWEInstance) -> None:
    store = RunOutputStore(tmp_path)
    store.predictions_path.write_text('{"other": {}}', encoding="utf-8")

    with (
        patch.object(Path, "read_text", side_effect=PermissionError("cannot read predictions")),
        pytest.raises(PermissionError, match="cannot read predictions"),
    ):
        store.save_instance_result(_result(sample_instance, success=False))

    assert store.predictions_path.read_text(encoding="utf-8") == '{"other": {}}'
    assert not (store.results_dir / f"{sample_instance.instance_id}.json").exists()
