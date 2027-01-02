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
import multiprocessing
import os
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from multiprocessing.synchronize import Event
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from filelock import FileLock

from swe_runner.common.models import AgentResult, InstanceResult, Prediction, SWEInstance
from swe_runner.run.io.output_store import RunOutputStore, RunResumeError, _write_json_atomic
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


@pytest.mark.parametrize("existing", [False, True])
def test_save_rejects_prediction_for_another_instance(tmp_path: Path, existing: bool) -> None:
    store = RunOutputStore(tmp_path / "run")
    case = _instance("team/case")
    prediction = Prediction(instance_id="team/Case", model_name_or_path="cosh", model_patch="new patch")
    if existing:
        store.write_prediction(prediction.model_copy(update={"model_patch": "previous patch"}))
        store.save_instance_result(
            InstanceResult(
                instance=case,
                prediction=None,
                agent_result=AgentResult(raw_output="", patch=None, success=False, duration_seconds=1),
                success=False,
            )
        )
        old_predictions = store.predictions_path.read_bytes()
        old_result = store.result_path(case.instance_id).read_bytes()

    result = InstanceResult(
        instance=case,
        prediction=prediction,
        agent_result=AgentResult(raw_output="", patch="new patch", success=True, duration_seconds=1),
        success=True,
    )
    with pytest.raises(ValueError, match="team/Case.*team/case"):
        store.save_instance_result(result)

    if existing:
        assert store.predictions_path.read_bytes() == old_predictions
        assert store.result_path(case.instance_id).read_bytes() == old_result
        assert store.load_attempted_instance_ids(successful_only=True) == set()
    else:
        assert not store.output_dir.exists()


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


@pytest.mark.parametrize("backup_first", [True, False])
@pytest.mark.parametrize("damaged", ['{"instance_id":"case","success":true,"success":false}', "[]", "{}"])
def test_unreadable_result_does_not_reinstate_an_old_success(tmp_path: Path, backup_first: bool, damaged: str) -> None:
    store = RunOutputStore(tmp_path)
    store.results_dir.mkdir()
    backup = store.results_dir / "legacy.json"
    current = store.results_dir / "case.json"
    backup.write_text('{"instance_id":"case","success":true,"agent_name":"cosh"}', encoding="utf-8")
    assert store.check_resume("cosh", successful_only=True) == {"case"}
    current.write_text(damaged, encoding="utf-8")
    paths = [backup, current] if backup_first else [current, backup]
    with patch("swe_runner.run.io.output_store._result_files", return_value=paths):
        assert store.load_attempted_instance_ids() == set()
        assert store.check_resume("cosh", successful_only=True) == set()
        with pytest.raises(RunResumeError, match="records agent"):
            store.check_resume("openclaw")


@pytest.mark.parametrize("case, recorded", [("case", "case "), ("team/case", "other")])
def test_bad_result_id_blocks_only_the_matching_legacy_copy(tmp_path: Path, case: str, recorded: str) -> None:
    store = RunOutputStore(tmp_path)
    current = store.results_dir / f"{case}.json"
    current.parent.mkdir(parents=True)
    for name, saved in [("old.json", case), ("copy.json", "unrelated")]:
        (store.results_dir / name).write_text(json.dumps({"instance_id": saved, "success": True}), encoding="utf-8")
    current.write_text(json.dumps({"instance_id": recorded, "success": True, "agent_name": "cosh"}), encoding="utf-8")

    assert store.load_attempted_instance_ids() == {"unrelated"}
    assert store.check_resume("cosh") == {"unrelated"}
    assert store.check_resume("cosh", successful_only=True) == {"unrelated"}
    if current.parent == store.results_dir:
        with pytest.raises(RunResumeError, match="records agent"):
            store.check_resume("openclaw")


def test_load_attempted_instance_ids_ignores_invalid_result_files(tmp_path: Path) -> None:
    results_dir = tmp_path / "results"
    results_dir.mkdir()
    (results_dir / "valid.json").write_text('{"instance_id": "inst-1"}', encoding="utf-8")
    (results_dir / "invalid.json").write_text("{not-json", encoding="utf-8")

    assert RunOutputStore(tmp_path).load_attempted_instance_ids() == {"inst-1"}


def test_resume_skips_result_over_integer_limit(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    limit = sys.get_int_max_str_digits()
    if not 0 < limit <= 100_000:
        pytest.skip("requires a bounded integer conversion limit")
    results = tmp_path / "results"
    results.mkdir()
    (results / "good.json").write_text('{"instance_id":"good","success":true}', encoding="utf-8")
    damaged = b'{"instance_id":"bad","success":true,"extra":' + b"9" * (limit + 1) + b"}"
    bad = results / "bad.json"
    bad.write_bytes(damaged)

    assert RunOutputStore(tmp_path).load_attempted_instance_ids(successful_only=True) == {"good"}
    assert f"OUTPUT_LOAD_ATTEMPTED_IDS_SKIP file={bad}" in caplog.text
    assert bad.read_bytes() == damaged


def test_resume_skips_decoder_recursion_only(tmp_path: Path) -> None:
    results = tmp_path / "results"
    results.mkdir()
    (results / "bad.json").write_text("{}", encoding="utf-8")
    store = RunOutputStore(tmp_path)
    with patch("swe_runner.run.io.output_store.json.loads", side_effect=RecursionError):
        assert store.load_attempted_instance_ids() == set()
    with patch.object(Path, "read_text", side_effect=RecursionError), pytest.raises(RecursionError):
        store.load_attempted_instance_ids()


def test_resume_still_rejects_a_different_agent(tmp_path: Path) -> None:
    results = tmp_path / "results"
    results.mkdir()
    (results / "old.json").write_text('{"instance_id":"old","agent_name":"other"}', encoding="utf-8")

    with pytest.raises(RunResumeError, match="records agent"):
        RunOutputStore(tmp_path).load_attempted_instance_ids(agent_name="cosh")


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


def _metadata_snapshot(name: str) -> RunMetadataSnapshot:
    return RunMetadataSnapshot(
        started_at_ns=10,
        ended_at_ns=20,
        agent_name="cosh",
        workers=1,
        instance_ids=[name],
        succeeded=1,
        metadata_mappings={"session_ids": {name: f"session-{name}"}},
    )


def _write_concurrent_metadata(
    directory: Path, name: str, started: Event, read: Event, release: Event | None = None
) -> None:
    store = RunOutputStore(directory)
    load = store._load_existing_run_metadata

    def observed_load() -> dict[str, Any] | None:
        payload = load()
        read.set()
        if release is not None and not release.wait(20):
            raise TimeoutError("Timed out waiting to release the first metadata read")
        return payload

    with patch.object(store, "_load_existing_run_metadata", observed_load):
        started.set()
        store.write_run_metadata(_metadata_snapshot(name))


@pytest.mark.parametrize("shared_directory", [True, False])
def test_run_metadata_lock_is_scoped_between_processes(tmp_path: Path, shared_directory: bool) -> None:
    store = RunOutputStore(tmp_path)
    store.write_run_metadata(_metadata_snapshot("seed"))
    ctx = multiprocessing.get_context("spawn")
    first_started, first_read, release, second_started, second_read = (ctx.Event() for _ in range(5))
    second_dir = tmp_path if shared_directory else tmp_path / "other"
    first = ctx.Process(target=_write_concurrent_metadata, args=(tmp_path, "first", first_started, first_read, release))
    second = ctx.Process(target=_write_concurrent_metadata, args=(second_dir, "second", second_started, second_read))
    processes = []
    try:
        first.start()
        processes.append(first)
        assert first_read.wait(10)
        second.start()
        processes.append(second)
        assert second_started.wait(10)
        if shared_directory:
            assert not second_read.wait(1), "second writer read stale metadata during the first transaction"
        else:
            assert second_read.wait(5), "an unrelated output directory was blocked"
    finally:
        release.set()
        for process in processes:
            process.join(10)
            if process.is_alive():
                process.terminate()
                process.join(5)
    assert all(process.exitcode == 0 for process in processes)
    assert second_read.is_set()
    payload = json.loads(store.run_metadata_path.read_text(encoding="utf-8"))
    stored_names = ["seed", "first", "second"] if shared_directory else ["seed", "first"]
    assert payload["instance_ids"] == stored_names
    assert payload["run_count"] == payload["attempt_count"] == payload["succeeded"] == len(stored_names)
    assert payload["session_ids"] == {name: f"session-{name}" for name in stored_names}
    if not shared_directory:
        other = json.loads(RunOutputStore(second_dir).run_metadata_path.read_text(encoding="utf-8"))
        assert other["instance_ids"] == ["second"]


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


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_write_json_atomic_rejects_nonfinite_floats(tmp_path: Path, stream: bool, value: float) -> None:
    target = tmp_path / "data.json"
    original = b'{"version": 1}'
    target.write_bytes(original)

    with pytest.raises(ValueError, match="Out of range float"):
        _write_json_atomic(target, {"version": 2, "values": [value]}, stream=stream)

    assert target.read_bytes() == original


def test_write_json_atomic_preserves_finite_float_formatting(tmp_path: Path) -> None:
    target = tmp_path / "data.json"
    payload = {"values": [sys.float_info.max, -sys.float_info.max, -0.0]}
    expected = json.dumps(payload, indent=2)

    for stream in (False, True):
        target.write_text("{}", encoding="utf-8")
        _write_json_atomic(target, payload, stream=stream)
        assert target.read_text(encoding="utf-8") == expected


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
    assert {entry.name for entry in tmp_path.iterdir()} - {".run_metadata.lock"} == {"run_metadata.json"}
    with FileLock(str(tmp_path / ".run_metadata.lock"), timeout=0):
        assert store.run_metadata_path.read_bytes() == original
    store.write_run_metadata(_metadata_snapshot("retry"))
    payload = json.loads(store.run_metadata_path.read_text(encoding="utf-8"))
    assert payload["instance_ids"] == ["inst-1", "retry"]


def test_write_run_metadata_preserves_history_on_duplicate_session_keys(tmp_path: Path) -> None:
    store = RunOutputStore(tmp_path)
    saved = rb'{"instance_ids":["old"],"attempt_count":3,"session_ids":{"old":"s1","\u006fld":"s2"}}'
    store.run_metadata_path.write_bytes(saved)
    snapshot = RunMetadataSnapshot(
        started_at_ns=30, ended_at_ns=40, agent_name="cosh", workers=1, instance_ids=["new"], succeeded=1
    )

    with pytest.raises(RunResumeError, match="run_metadata.json.*duplicate"):
        store.write_run_metadata(snapshot)

    assert store.run_metadata_path.read_bytes() == saved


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
    assert {entry.name for entry in tmp_path.iterdir()} - {".run_metadata.lock"} == {"run_metadata.json"}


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
