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

"""Tests for the run output store."""

from __future__ import annotations

import json
import logging
import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from swe_runner.common.models import AgentResult, InstanceResult, Prediction, SWEInstance
from swe_runner.run.io.output_store import RunOutputStore, _write_json_atomic
from swe_runner.run.io.run_metadata import RunMetadataSnapshot


def _instance(instance_id: str = "inst-1") -> SWEInstance:
    return SWEInstance(
        instance_id=instance_id,
        repo="example/repo",
        version="1.0",
        base_commit="abc123",
        problem_statement="Fix it",
        patch="",
        test_patch="",
    )


def test_save_instance_result_writes_result_and_prediction(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    result = InstanceResult(
        instance=_instance(),
        prediction=Prediction(instance_id="inst-1", model_name_or_path="cosh", model_patch="diff"),
        agent_result=AgentResult(
            raw_output="ok",
            patch="diff",
            success=True,
            duration_seconds=1.5,
            metadata={"session_id": "sess-1"},
        ),
        success=True,
    )

    store.save_instance_result(result)

    result_payload = json.loads((tmp_path / "results" / "inst-1.json").read_text(encoding="utf-8"))
    predictions = json.loads((tmp_path / "preds.json").read_text(encoding="utf-8"))
    assert result_payload["instance_id"] == "inst-1"
    assert result_payload["session_id"] == "sess-1"
    assert predictions["inst-1"]["model_patch"] == "diff"


def _attempt(instance_id: str, model_patch: str | None) -> InstanceResult:
    prediction = (
        Prediction(instance_id=instance_id, model_name_or_path="cosh", model_patch=model_patch)
        if model_patch is not None
        else None
    )
    return InstanceResult(
        instance=_instance(instance_id),
        prediction=prediction,
        agent_result=AgentResult(
            raw_output="done", patch=model_patch, success=prediction is not None, duration_seconds=1.0
        ),
        success=prediction is not None,
    )


@pytest.mark.parametrize("successful_only", [False, True])
def test_resume_retries_successful_summary_missing_prediction(tmp_path: Path, successful_only: bool) -> None:
    store = RunOutputStore(tmp_path)
    incomplete = _attempt("team/job/missing", "missing patch")
    store.write_instance_result_file(incomplete)
    store.save_instance_result(_attempt("complete", "saved patch"))
    store.save_instance_result(_attempt("failed", None))
    (store.results_dir / "legacy.json").write_text('{"instance_id":"legacy","success":true}', encoding="utf-8")

    expected = {"complete", "legacy"} if successful_only else {"complete", "legacy", "failed"}
    assert store.load_attempted_instance_ids(successful_only=successful_only) == expected
    assert store.check_resume("cosh", successful_only=successful_only, candidates=[incomplete.instance]) == expected

    store.save_instance_result(incomplete)
    assert store.check_resume("cosh", successful_only=successful_only) == expected | {"team/job/missing"}


@pytest.mark.parametrize("previous_patch", [None, "old patch"])
def test_prediction_publish_error_does_not_change_summary(
    tmp_path: Path, previous_patch: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RunOutputStore(tmp_path)
    marker = store.results_dir / "inst-1.json"
    old_prediction = None
    old_summary = None
    if previous_patch is not None:
        store.save_instance_result(_attempt("inst-1", previous_patch))
        old_prediction = store.predictions_path.read_bytes()
        old_summary = marker.read_bytes()
    replace = os.replace

    def fail_prediction_replace(src: Path, dst: Path) -> None:
        if dst == store.predictions_path:
            raise OSError("prediction publish failed")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_prediction_replace)
    with pytest.raises(OSError, match="prediction publish failed"):
        store.save_instance_result(_attempt("inst-1", "new patch"))

    if old_summary is None:
        assert not marker.exists()
        assert not store.predictions_path.exists()
        assert store.check_resume("cosh") == set()
    else:
        assert marker.read_bytes() == old_summary
        assert store.predictions_path.read_bytes() == old_prediction
        assert store.check_resume("cosh") == {"inst-1"}
    assert not list(tmp_path.glob("**/.*"))


@pytest.mark.parametrize(
    ("previous_patch", "new_patch", "use_copy"),
    [
        (None, "new patch", False),
        ("old patch", "new patch", False),
        ("old patch", None, False),
        ("old patch", None, True),
    ],
)
def test_summary_publish_error_restores_previous_output(
    tmp_path: Path, previous_patch: str | None, new_patch: str | None, use_copy: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RunOutputStore(tmp_path)
    marker = store.results_dir / "inst-1.json"
    old_prediction = None
    old_summary = None
    if previous_patch is not None:
        store.save_instance_result(_attempt("inst-1", previous_patch))
        store.save_instance_result(_attempt("other", "other patch"))
        old_prediction = store.predictions_path.read_bytes()
        old_summary = marker.read_bytes()
    replace = os.replace

    def fail_summary_replace(src: Path, dst: Path) -> None:
        if dst == marker:
            current = json.loads(store.predictions_path.read_text(encoding="utf-8"))
            if new_patch is None:
                assert "inst-1" not in current
            else:
                assert current["inst-1"]["model_patch"] == new_patch
            raise OSError("summary publish failed")
        replace(src, dst)

    def no_hard_links(*args: Any, **kwargs: Any) -> None:
        raise NotImplementedError("no hard links")

    monkeypatch.setattr(os, "replace", fail_summary_replace)
    if use_copy:
        monkeypatch.setattr(os, "link", no_hard_links)
    with pytest.raises(OSError, match="summary publish failed"):
        store.save_instance_result(_attempt("inst-1", new_patch))

    if old_summary is None:
        assert not marker.exists()
        assert not store.predictions_path.exists()
        assert store.check_resume("cosh") == set()
    else:
        assert marker.read_bytes() == old_summary
        assert store.predictions_path.read_bytes() == old_prediction
        assert store.check_resume("cosh") == {"inst-1", "other"}
    assert not list(tmp_path.glob("**/.*"))


def test_rollback_failure_invalidates_only_the_affected_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RunOutputStore(tmp_path)
    store.save_instance_result(_attempt("inst-1", "old patch"))
    store.save_instance_result(_attempt("other", "other patch"))
    marker = store.results_dir / "inst-1.json"
    replace = os.replace

    def fail_summary_and_rollback(src: Path, dst: Path) -> None:
        if dst == marker:
            raise OSError("summary publish failed")
        if dst == store.predictions_path and src.name == dst.name:
            raise OSError("prediction restore failed")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_summary_and_rollback)
    with pytest.raises(OSError, match="prediction restore failed") as failure:
        store.save_instance_result(_attempt("inst-1", "new patch"))

    assert isinstance(failure.value.__context__, OSError)
    assert str(failure.value.__context__) == "summary publish failed"
    assert not marker.exists()
    assert store.check_resume("cosh") == {"other"}
    assert not list(tmp_path.glob("**/.*"))


def test_concurrent_writer_is_not_lost_on_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = RunOutputStore(tmp_path)
    store.save_instance_result(_attempt("inst-1", "old patch"))
    replace = os.replace
    summary_started = threading.Event()
    release_summary = threading.Event()
    other_started = threading.Event()
    other_published = threading.Event()

    def fail_first_summary(src: Path, dst: Path) -> None:
        if dst == store.results_dir / "inst-1.json":
            summary_started.set()
            assert release_summary.wait(timeout=5)
            raise OSError("summary publish failed")
        replace(src, dst)

    def save_other() -> None:
        other_started.set()
        RunOutputStore(tmp_path).save_instance_result(_attempt("other", "other patch"))
        other_published.set()

    monkeypatch.setattr(os, "replace", fail_first_summary)
    with ThreadPoolExecutor(max_workers=2) as executor:
        failing = executor.submit(store.save_instance_result, _attempt("inst-1", "new patch"))
        try:
            assert summary_started.wait(timeout=5)
            other = executor.submit(save_other)
            assert other_started.wait(timeout=5)
            assert not other_published.wait(timeout=0.1)
        finally:
            release_summary.set()
        with pytest.raises(OSError, match="summary publish failed"):
            failing.result(timeout=5)
        other.result(timeout=5)

    predictions = json.loads(store.predictions_path.read_text(encoding="utf-8"))
    assert {case: prediction["model_patch"] for case, prediction in predictions.items()} == {
        "inst-1": "old patch",
        "other": "other patch",
    }
    assert store.check_resume("cosh") == {"inst-1", "other"}
    assert not list(tmp_path.glob("**/.*"))


@pytest.mark.parametrize("success", [True, False])
def test_resume_finds_saved_namespaced_instance(tmp_path: Path, success: bool) -> None:
    store = RunOutputStore(tmp_path)
    name = "team/project/case-1"
    result = InstanceResult(
        instance=_instance(name),
        agent_result=AgentResult(raw_output="done", patch=None, success=success, duration_seconds=1.0),
        prediction=None,
        success=success,
    )
    store.write_instance_result_file(result)
    nested = tmp_path / "results/team/project"
    assert (nested / "case-1.json").is_file()
    # A nested backup must not cause an unrelated task to be skipped.
    (nested / "backup.json").write_text('{"instance_id":"other","success":true}', encoding="utf-8")
    (nested / "partial.json").write_text("{", encoding="utf-8")

    resumed = RunOutputStore(tmp_path)
    assert resumed.load_attempted_instance_ids() == {name}
    assert resumed.load_attempted_instance_ids(successful_only=True) == ({name} if success else set())


def test_load_attempted_instance_ids_ignores_invalid_result_files(tmp_path: Path) -> None:
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "valid.json").write_text('{"instance_id": "inst-1"}', encoding="utf-8")
    (results_dir / "invalid.json").write_text("{not-json", encoding="utf-8")

    assert RunOutputStore(tmp_path).load_attempted_instance_ids() == {"inst-1"}


def test_load_attempted_instance_ids_skips_undecodable_result_files(tmp_path: Path) -> None:
    """A result file with invalid UTF-8 must not abort batch resume.

    The strict UTF-8 read raises UnicodeDecodeError, which the per-file
    skip-and-warn guard must cover like it already covers malformed JSON —
    otherwise one damaged results/*.json file aborts run_batch() before
    prepare_batch() or any instance runs.
    """
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "healthy.json").write_text('{"instance_id": "inst-1"}', encoding="utf-8")
    damaged = b'{"instance_id": "inst-2", "raw_output": "\xff"}'
    (results_dir / "damaged.json").write_bytes(damaged)

    assert RunOutputStore(tmp_path).load_attempted_instance_ids() == {"inst-1"}
    # The damaged file keeps its bytes: no replacement decode, no rewrite.
    assert (results_dir / "damaged.json").read_bytes() == damaged


def test_load_attempted_instance_ids_skips_truncated_multibyte_result_files(tmp_path: Path) -> None:
    """A truncated multibyte sequence is not decodable either and must be skipped."""
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "healthy.json").write_text('{"instance_id": "inst-1"}', encoding="utf-8")
    # "\u4e2d" is U+4E2D (E4 B8 AD); keeping only E4 B8 truncates the sequence.
    (results_dir / "truncated.json").write_bytes(b'{"instance_id": "inst-2", "note": "\xe4\xb8"}')

    assert RunOutputStore(tmp_path).load_attempted_instance_ids() == {"inst-1"}


def test_load_attempted_instance_ids_skips_utf16_result_files(tmp_path: Path) -> None:
    """A UTF-16 result file decodes as garbage bytes under strict UTF-8; skip it."""
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "healthy.json").write_text('{"instance_id": "inst-1"}', encoding="utf-8")
    (results_dir / "utf16.json").write_bytes('{"instance_id": "inst-2"}'.encode("utf-16"))

    assert RunOutputStore(tmp_path).load_attempted_instance_ids() == {"inst-1"}


def test_load_attempted_instance_ids_warns_on_undecodable_result_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The skip must go through the existing warning so operators see which file was skipped."""
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "healthy.json").write_text('{"instance_id": "inst-1"}', encoding="utf-8")
    (results_dir / "damaged.json").write_bytes(b'{"instance_id": "inst-2", "raw_output": "\xff"}')

    with caplog.at_level(logging.WARNING, logger="swe_runner.run.io.output_store"):
        assert RunOutputStore(tmp_path).load_attempted_instance_ids() == {"inst-1"}

    skip_records = [r for r in caplog.records if r.getMessage().startswith("OUTPUT_LOAD_ATTEMPTED_IDS_SKIP")]
    assert len(skip_records) == 1
    assert "damaged.json" in skip_records[0].getMessage()
    assert "healthy.json" not in skip_records[0].getMessage()


def test_load_attempted_instance_ids_skips_duplicate_success_fields(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Duplicate fields are malformed regardless of which value comes last."""
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    payloads = {
        "ok": '{"instance_id":"ok","success":true}',
        "failed": '{"instance_id":"failed","success":false}',
        "a": '{"instance_id":"a","success":false,"success":true}',
        "b": '{"instance_id":"b","success":true,"success":false}',
    }
    for name, payload in payloads.items():
        (results_dir / f"{name}.json").write_text(payload, encoding="utf-8")

    store = RunOutputStore(tmp_path)
    with caplog.at_level(logging.WARNING, logger="swe_runner.run.io.output_store"):
        assert store.load_attempted_instance_ids(successful_only=False) == {"ok", "failed"}
        assert store.load_attempted_instance_ids(successful_only=True) == {"ok"}
        assert store.check_resume("cosh", successful_only=True) == {"ok"}

    skip_records = [r for r in caplog.records if r.getMessage().startswith("OUTPUT_LOAD_ATTEMPTED_IDS_SKIP")]
    assert len(skip_records) == 6
    assert all("a.json" in r.getMessage() or "b.json" in r.getMessage() for r in skip_records)


def test_load_attempted_instance_ids_skips_nested_duplicate_fields(tmp_path: Path) -> None:
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "ok.json").write_text('{"instance_id":"ok","success":true}', encoding="utf-8")
    (results_dir / "nested.json").write_text(
        '{"instance_id":"nested","success":true,"agent_result":{"success":false,"success":true}}',
        encoding="utf-8",
    )

    assert RunOutputStore(tmp_path).load_attempted_instance_ids() == {"ok"}
    assert RunOutputStore(tmp_path).load_attempted_instance_ids(successful_only=True) == {"ok"}


def test_write_run_metadata_merges_existing_payload(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    store.write_run_metadata(
        RunMetadataSnapshot(
            started_at_ns=10,
            ended_at_ns=20,
            agent_name="cosh",
            workers=1,
            instance_ids=["inst-1"],
            succeeded=1,
        )
    )

    metadata_path = store.write_run_metadata(
        RunMetadataSnapshot(
            started_at_ns=30,
            ended_at_ns=40,
            agent_name="cosh",
            workers=2,
            instance_ids=["inst-2"],
            succeeded=0,
            metadata_mappings={"session_ids": {"inst-2": "sess-2"}},
        )
    )

    payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert payload["instance_ids"] == ["inst-1", "inst-2"]
    assert payload["attempt_count"] == 2
    assert payload["run_count"] == 2
    assert payload["session_ids"] == {"inst-2": "sess-2"}


def test_write_json_atomic_cleans_up_temp_file_on_replace_failure(tmp_path: Path) -> None:
    target = tmp_path / "data.json"
    target.write_text('{"version": 1}', encoding="utf-8")
    original = target.read_bytes()

    with (
        patch("swe_runner.run.io.output_store.os.replace", side_effect=PermissionError("replace failed")),
        pytest.raises(PermissionError, match="replace failed"),
    ):
        _write_json_atomic(target, {"version": 2})

    assert target.read_bytes() == original
    assert [entry.name for entry in tmp_path.iterdir()] == ["data.json"]


def test_write_json_atomic_does_not_create_temp_file_on_serialization_error(tmp_path: Path) -> None:
    target = tmp_path / "data.json"
    target.write_text('{"version": 1}', encoding="utf-8")
    original = target.read_bytes()

    with pytest.raises(TypeError):
        _write_json_atomic(target, {"bad": object()})

    assert target.read_bytes() == original
    assert [entry.name for entry in tmp_path.iterdir()] == ["data.json"]


def test_write_json_atomic_unlinks_temp_file_when_write_text_fails(tmp_path: Path) -> None:
    target = tmp_path / "data.json"
    target.write_text('{"version": 1}', encoding="utf-8")
    original = target.read_bytes()

    with (
        patch.object(Path, "write_text", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        _write_json_atomic(target, {"version": 2})

    assert target.read_bytes() == original
    assert [entry.name for entry in tmp_path.iterdir()] == ["data.json"]


def test_write_json_atomic_cleans_up_temp_file_on_keyboard_interrupt(tmp_path: Path) -> None:
    target = tmp_path / "data.json"
    target.write_text('{"version": 1}', encoding="utf-8")
    original = target.read_bytes()

    with (
        patch("swe_runner.run.io.output_store.os.replace", side_effect=KeyboardInterrupt("interrupted")),
        pytest.raises(KeyboardInterrupt, match="interrupted"),
    ):
        _write_json_atomic(target, {"version": 2})

    assert target.read_bytes() == original
    assert [entry.name for entry in tmp_path.iterdir()] == ["data.json"]


def test_write_json_atomic_closes_fd_and_unlinks_when_setup_interrupted(tmp_path: Path) -> None:
    target = tmp_path / "data.json"
    target.write_text('{"version": 1}', encoding="utf-8")
    original = target.read_bytes()

    with (
        patch("swe_runner.run.io.output_store.Path", side_effect=KeyboardInterrupt("early interrupt")),
        pytest.raises(KeyboardInterrupt, match="early interrupt"),
    ):
        _write_json_atomic(target, {"version": 2})

    assert target.read_bytes() == original
    assert [entry.name for entry in tmp_path.iterdir()] == ["data.json"]


def test_write_json_atomic_preserves_existing_file_mode(tmp_path: Path) -> None:
    target = tmp_path / "data.json"
    chmod_calls: list[tuple[str, int]] = []
    real_chmod = os.chmod

    def _recording_chmod(path: os.PathLike[str] | str, mode: int) -> None:
        chmod_calls.append((os.fspath(path), mode))
        real_chmod(path, mode)

    with patch("swe_runner.run.io.output_store.os.chmod", side_effect=_recording_chmod):
        _write_json_atomic(target, {"version": 1})
        assert chmod_calls == []

        expected_mode = stat.S_IMODE(target.stat().st_mode)
        _write_json_atomic(target, {"version": 2})

    assert len(chmod_calls) == 1
    assert chmod_calls[0][1] == expected_mode
    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 2}
    assert [entry.name for entry in tmp_path.iterdir()] == ["data.json"]


def test_write_json_atomic_uses_unique_temp_files_for_concurrent_writes(tmp_path: Path) -> None:
    target = tmp_path / "data.json"
    barrier = threading.Barrier(2)
    record_lock = threading.Lock()
    replace_lock = threading.Lock()
    staged_names: list[str] = []
    staged_existed_at_barrier: list[bool] = []
    real_replace = os.replace

    def _coordinated_replace(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        src_path = Path(src)
        with record_lock:
            staged_names.append(src_path.name)
        barrier.wait(timeout=5.0)
        with record_lock:
            staged_existed_at_barrier.append(src_path.exists())
        with replace_lock:
            real_replace(src, dst)

    with (
        patch("swe_runner.run.io.output_store.os.replace", side_effect=_coordinated_replace),
        ThreadPoolExecutor(max_workers=2) as executor,
    ):
        futures = [executor.submit(_write_json_atomic, target, {"writer": i}) for i in range(2)]
        for future in futures:
            future.result()

    assert len(staged_names) == 2
    assert len(set(staged_names)) == 2
    assert f"{target.name}.tmp" not in staged_names
    assert staged_existed_at_barrier == [True, True]
    assert [entry.name for entry in tmp_path.iterdir()] == ["data.json"]
    assert json.loads(target.read_text(encoding="utf-8")) in ({"writer": 0}, {"writer": 1})


def test_write_run_metadata_is_atomic_and_preserves_existing_on_replace_failure(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    store.write_run_metadata(
        RunMetadataSnapshot(
            started_at_ns=10,
            ended_at_ns=20,
            agent_name="cosh",
            workers=1,
            instance_ids=["inst-1"],
            succeeded=1,
        )
    )
    original = store.run_metadata_path.read_bytes()

    with (
        patch("swe_runner.run.io.output_store.os.replace", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        store.write_run_metadata(
            RunMetadataSnapshot(
                started_at_ns=30,
                ended_at_ns=40,
                agent_name="cosh",
                workers=1,
                instance_ids=["inst-2"],
                succeeded=1,
            )
        )

    assert store.run_metadata_path.read_bytes() == original
    assert [entry.name for entry in tmp_path.iterdir()] == ["run_metadata.json"]


def test_write_run_metadata_concurrent_writers_do_not_lose_runs(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    total_writers = 6
    original_load = store._load_existing_run_metadata
    counter_lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0

    def _delayed_load() -> dict[str, Any] | None:
        nonlocal in_flight, max_in_flight
        with counter_lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            payload = original_load()
            time.sleep(0.005)
            return payload
        finally:
            with counter_lock:
                in_flight -= 1

    def _write_one(index: int) -> None:
        store.write_run_metadata(
            RunMetadataSnapshot(
                started_at_ns=100 + index * 10,
                ended_at_ns=105 + index * 10,
                agent_name="cosh",
                workers=1,
                instance_ids=[f"inst-{index}"],
                succeeded=1,
            )
        )

    with (
        patch.object(store, "_load_existing_run_metadata", side_effect=_delayed_load),
        ThreadPoolExecutor(max_workers=total_writers) as executor,
    ):
        futures = [executor.submit(_write_one, i) for i in range(total_writers)]
        for future in futures:
            future.result()

    assert max_in_flight == 1
    payload = json.loads(store.run_metadata_path.read_text(encoding="utf-8"))
    assert payload["run_count"] == total_writers
    assert payload["attempt_count"] == total_writers
    assert sorted(payload["instance_ids"]) == [f"inst-{i}" for i in range(total_writers)]
    assert [entry.name for entry in tmp_path.iterdir()] == ["run_metadata.json"]


def test_write_prediction_and_remove_prediction_clean_up_temp_files_on_replace_failure(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    store.write_prediction(Prediction(instance_id="inst-1", model_name_or_path="cosh", model_patch="diff-1"))
    original = store.predictions_path.read_bytes()

    with (
        patch("swe_runner.run.io.output_store.os.replace", side_effect=OSError("replace failed")),
        pytest.raises(OSError, match="replace failed"),
    ):
        store.write_prediction(Prediction(instance_id="inst-2", model_name_or_path="cosh", model_patch="diff-2"))

    assert store.predictions_path.read_bytes() == original
    assert [entry.name for entry in tmp_path.iterdir()] == ["preds.json"]

    with (
        patch("swe_runner.run.io.output_store.os.replace", side_effect=OSError("replace failed")),
        pytest.raises(OSError, match="replace failed"),
    ):
        store._remove_prediction("inst-1")

    assert store.predictions_path.read_bytes() == original
    assert [entry.name for entry in tmp_path.iterdir()] == ["preds.json"]


def test_write_instance_result_file_is_atomic_and_preserves_existing_on_replace_failure(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    first = InstanceResult(
        instance=_instance("inst-1"),
        prediction=None,
        agent_result=AgentResult(raw_output="first", patch=None, success=True, duration_seconds=1.0),
        success=True,
    )
    second = InstanceResult(
        instance=_instance("inst-1"),
        prediction=None,
        agent_result=AgentResult(raw_output="second", patch=None, success=False, duration_seconds=2.0, error="boom"),
        success=False,
    )
    store.write_instance_result_file(first)
    result_path = store.results_dir / "inst-1.json"
    original = result_path.read_bytes()

    with (
        patch("swe_runner.run.io.output_store.os.replace", side_effect=OSError("replace failed")),
        pytest.raises(OSError, match="replace failed"),
    ):
        store.write_instance_result_file(second)

    assert result_path.read_bytes() == original
    assert [entry.name for entry in store.results_dir.iterdir()] == ["inst-1.json"]
