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

    def interrupted_dump(payload: object, stream: TextIO, *, indent: int) -> None:
        stream.write(json.dumps(payload, indent=indent)[:8])
        raise OSError(errno.ENOSPC, "simulated full output disk")

    failed = _result(sample_instance, success=False)
    with monkeypatch.context() as patch:
        patch.setattr(json, "dump", interrupted_dump)
        with pytest.raises(OSError) as exc:
            store.save_instance_result(failed)
    assert exc.value.errno == errno.ENOSPC
    assert store.predictions_path.read_bytes() == previous_predictions
    assert result_path.read_bytes() == previous_result

    store.save_instance_result(failed)
    predictions = json.loads(store.predictions_path.read_bytes())
    assert predictions == {"other": json.loads(previous_predictions)["other"]}
    assert store.load_attempted_instance_ids(successful_only=True) == {"other"}
