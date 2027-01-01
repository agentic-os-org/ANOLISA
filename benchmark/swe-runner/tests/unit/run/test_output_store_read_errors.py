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

"""A failed read must not replace predictions from an earlier run."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from swe_runner.common.models import AgentResult, InstanceResult, Prediction, SWEInstance
from swe_runner.run.io.output_store import RunOutputStore, RunResumeError, load_run_metadata
from swe_runner.run.io.run_metadata import RunMetadataSnapshot


@pytest.mark.parametrize("number", ["1e400", "-1e400", "NaN", "Infinity", "-Infinity"])
def test_nonfinite_prediction_preserves_history(tmp_path: Path, number: str) -> None:
    store = RunOutputStore(tmp_path)
    original = b'{"old":{"model_patch":"p","metrics":[' + number.encode() + b']}}'
    store.predictions_path.write_bytes(original)
    new = Prediction(instance_id="new", model_name_or_path="test", model_patch="patch")
    with pytest.raises(RunResumeError, match="preds.json.*non-finite"):
        store.check_resume("test", successful_only=False, candidates=[])
    with pytest.raises(RunResumeError, match="preds.json.*non-finite"):
        store.write_prediction(new)
    assert store.predictions_path.read_bytes() == original


@pytest.mark.parametrize("number", ["9007199254740993.0", "0.10000000000000001", "-1e-400", "1e-99999999999999999999"])
@pytest.mark.parametrize("as_list", [False, True])
def test_lossy_prediction_update_preserves_history(tmp_path: Path, number: str, as_list: bool) -> None:
    store = RunOutputStore(tmp_path)
    prior = '{"instance_id":"old","model_patch":"p","metrics":[' + number + ']}'
    other = '{"instance_id":"other","model_patch":"q"}'
    payload = f'[{prior},{other}]' if as_list else f'{{"old":{prior},"other":{other}}}'
    original = payload.encode()
    store.predictions_path.write_bytes(original)
    new = Prediction(instance_id="new", model_name_or_path="test", model_patch="patch")

    with pytest.raises(RunResumeError, match="preds.json.*precision"):
        store.check_resume("test")
    with pytest.raises(RunResumeError, match="preds.json.*precision"):
        store.write_prediction(new)
    with pytest.raises(RunResumeError, match="preds.json.*precision"):
        store._remove_prediction("other")
    assert store.predictions_path.read_bytes() == original


def test_prediction_update_allows_round_trip_decimals(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    store.predictions_path.write_bytes(b'{"old":{"metrics":[0.1,1.2300,15e-2,9007199254740993]}}')
    store.write_prediction(Prediction(instance_id="new", model_name_or_path="test", model_patch="patch"))
    saved = json.loads(store.predictions_path.read_bytes())
    assert saved["old"]["metrics"] == [0.1, 1.23, 0.15, 9007199254740993]
    assert "new" in saved


def test_prediction_exponent_can_follow_a_chunk_boundary(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    # The mantissa alone overflows, but the exponent in the next read makes it finite.
    prefix = '{"old":{"model_patch":"Infinity","cost":' + "1" + "0" * 400 + ".0"
    store.predictions_path.write_text(prefix.rjust(64 * 1024) + "e-400}}", encoding="utf-8")
    store.write_prediction(Prediction(instance_id="new", model_name_or_path="test", model_patch="patch"))
    saved = json.loads(store.predictions_path.read_bytes())
    assert saved["old"] == {"model_patch": "Infinity", "cost": 1.0}
    assert "new" in saved


def test_read_error_preserves_existing_predictions_and_allows_retry(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    old = Prediction(instance_id="old", model_name_or_path="test", model_patch="old patch")
    new = Prediction(instance_id="new", model_name_or_path="test", model_patch="new patch")
    store.write_prediction(old)
    original = store.predictions_path.read_bytes()

    with (
        patch.object(Path, "open", side_effect=PermissionError("transient read failure")),
        pytest.raises(PermissionError, match="transient read failure"),
    ):
        store.write_prediction(new)

    assert store.predictions_path.read_bytes() == original
    assert not (tmp_path / "preds.json.tmp").exists()
    store.write_prediction(new)
    assert set(json.loads(store.predictions_path.read_text(encoding="utf-8"))) == {"old", "new"}


def test_inaccurate_existence_probe_does_not_hide_read_errors(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    prediction = Prediction(instance_id="new", model_name_or_path="test", model_patch="patch")
    store.predictions_path.write_text('{"old": {}}', encoding="utf-8")

    with (
        patch.object(Path, "exists", return_value=False),
        patch.object(Path, "open", side_effect=PermissionError("cannot read predictions")),
        pytest.raises(PermissionError, match="cannot read predictions"),
    ):
        store.write_prediction(prediction)

    assert store.predictions_path.read_text(encoding="utf-8") == '{"old": {}}'


def test_failed_prediction_write_does_not_mark_new_instance_as_attempted(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    store.predictions_path.write_text('{"old": {}}', encoding="utf-8")
    instance = SWEInstance(
        instance_id="new",
        repo="example/repo",
        version="1",
        base_commit="abc",
        problem_statement="test",
        patch="",
        test_patch="",
    )
    result = InstanceResult(
        instance=instance,
        prediction=Prediction(instance_id="new", model_name_or_path="test", model_patch="patch"),
        agent_result=AgentResult(raw_output="", patch="patch", success=True, duration_seconds=1),
        success=True,
    )

    with (
        patch.object(Path, "open", side_effect=PermissionError("cannot read predictions")),
        pytest.raises(PermissionError),
    ):
        store.save_instance_result(result)

    assert "new" not in store.load_attempted_instance_ids()
    store.save_instance_result(result)
    assert "new" in store.load_attempted_instance_ids()


def test_invalid_utf8_retains_existing_recovery_behavior(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    store.predictions_path.write_bytes(b"\xff")
    prediction = Prediction(instance_id="new", model_name_or_path="test", model_patch="patch")

    store.write_prediction(prediction)

    assert list(json.loads(store.predictions_path.read_text(encoding="utf-8"))) == ["new"]


def _metadata_snapshot(instance_id: str, started_at_ns: int) -> RunMetadataSnapshot:
    return RunMetadataSnapshot(
        started_at_ns=started_at_ns,
        ended_at_ns=started_at_ns + 10,
        agent_name="cosh",
        workers=1,
        instance_ids=[instance_id],
        succeeded=1,
    )


@pytest.mark.parametrize("limit", [ValueError("integer digit limit"), RecursionError("too deep")])
def test_metadata_decoder_limit_preserves_history(tmp_path: Path, limit: Exception) -> None:
    store = RunOutputStore(tmp_path)
    store.write_run_metadata(_metadata_snapshot("old", 10))
    before = store.run_metadata_path.read_bytes()
    with patch("swe_runner.run.io.output_store.json.loads", side_effect=limit):
        with pytest.raises(RunResumeError, match="run_metadata.json"):
            store.check_resume("other")
        with pytest.raises(RunResumeError, match="run_metadata.json"):
            store.write_run_metadata(_metadata_snapshot("new", 30))
    assert store.run_metadata_path.read_bytes() == before
    store.write_run_metadata(_metadata_snapshot("new", 30))
    assert load_run_metadata(store.run_metadata_path)["instance_ids"] == ["old", "new"]


def test_run_metadata_read_error_preserves_existing_and_allows_retry(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    store.write_run_metadata(_metadata_snapshot("old", 10))
    original = store.run_metadata_path.read_bytes()

    with (
        patch.object(Path, "read_text", side_effect=PermissionError("transient read failure")),
        pytest.raises(PermissionError, match="transient read failure"),
    ):
        store.write_run_metadata(_metadata_snapshot("new", 30))

    assert store.run_metadata_path.read_bytes() == original
    store.write_run_metadata(_metadata_snapshot("new", 30))
    payload = load_run_metadata(store.run_metadata_path)
    assert payload["instance_ids"] == ["old", "new"]
    assert payload["run_count"] == 2


def test_inaccurate_run_metadata_existence_probe_does_not_hide_read_errors(
    tmp_path: Path,
) -> None:
    store = RunOutputStore(tmp_path)
    store.write_run_metadata(_metadata_snapshot("old", 10))
    original = store.run_metadata_path.read_bytes()

    with (
        patch.object(Path, "exists", return_value=False),
        patch.object(Path, "read_text", side_effect=PermissionError("cannot read run metadata")),
        pytest.raises(PermissionError, match="cannot read run metadata"),
    ):
        store.write_run_metadata(_metadata_snapshot("new", 30))

    assert store.run_metadata_path.read_bytes() == original
