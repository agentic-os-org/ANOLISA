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

"""Offline unit & integration tests for ClawEval batch checkpointing and resume."""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import threading
import time
import types
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import pytest

from ce_runner import batch_resume, batch_runner, run_task


def _trial_entry(
    task_id: str,
    trial_num: int,
    *,
    score: float = 0.85,
    passed: bool = True,
    error: str | None = None,
    trace_file: str | None = None,
    session_archive_file: str | None = None,
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "trial": {
            "trial": trial_num,
            "task_score": score,
            "passed": passed,
            "completion": score,
            "robustness": score,
            "communication": score,
            "safety": 1.0,
            "error": error,
            "wall_time_s": 1.5,
            "session_id": f"sid-{task_id}-t{trial_num}",
            "trace_file": trace_file,
            "session_archive_file": session_archive_file,
            "session_origin_file": "",
        },
    }


def _make_task_dir(root: Path, dirname: str, task_id: str) -> Path:
    task_dir = root / dirname
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "task.yaml").write_text(
        f"task_id: {task_id}\ntask_name: Name {task_id}\ndifficulty: medium\n",
        encoding="utf-8",
    )
    return task_dir


# ---------------------------------------------------------------------------
# 1. atomic_write_json & validate_resume_args
# ---------------------------------------------------------------------------


def test_atomic_write_json_writes_utf8_and_leaves_no_temp_files(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "batch_checkpoint.json"
    batch_resume.atomic_write_json(target, {"key": "中文", "count": 3})

    assert target.is_file()
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data == {"key": "中文", "count": 3}
    siblings = [p.name for p in target.parent.iterdir()]
    assert siblings == ["batch_checkpoint.json"]
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_checkpoint_json_batches_writes_without_changing_bytes(tmp_path, monkeypatch):
    target = tmp_path / "report.json"
    payload = [{"name": "中文\n🚀", "scores": [0.25, None, True]}] * 1500
    payload.insert(700, {"detail": "大" * 40000})
    expected = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    dump = json.dump
    lengths = []

    def track(payload, stream, **options):
        def write(part):
            lengths.append(len(part))
            return stream.write(part)

        dump(payload, types.SimpleNamespace(write=write), **options)

    monkeypatch.setattr(json, "dump", track)
    batch_resume.atomic_write_json(target, payload)
    assert target.read_bytes() == expected.replace("\n", os.linesep).encode("utf-8")
    # Neither one write per punctuation mark nor the whole report at once.
    assert 1 < len(lengths) < len(payload)
    assert max(lengths) < len(expected) // 2


def test_atomic_write_json_cleans_up_temp_file_on_serialization_error(tmp_path: Path) -> None:
    target = tmp_path / "broken.json"
    with pytest.raises(TypeError):
        batch_resume.atomic_write_json(target, {"bad": object()})

    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_validate_resume_args_rejects_standalone_retry_failed() -> None:
    with pytest.raises(ValueError, match="--retry-failed requires --resume-from"):
        batch_resume.validate_resume_args(None, True)


@pytest.mark.parametrize("retry_failed", [False, True])
def test_resume_uses_the_exact_directory_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retry_failed: bool) -> None:
    monkeypatch.chdir(tmp_path)
    other = tmp_path / "batch"
    other.mkdir()
    requested = tmp_path / " batch"
    requested.mkdir()

    for folder, task in ((other, "T001"), (requested, "T002")):
        batch_resume.write_batch_checkpoint(
            folder,
            [_trial_entry(task, 1)],
            task_meta={"T001": {}, "T002": {}},
            trials_per_task=1,
            chunk_size=2,
            n_chunks=1,
        )

    selected = batch_resume.validate_resume_args(" batch", retry_failed)
    assert selected is not None
    retained, _ = batch_resume.load_resume_state(selected, ["T001", "T002"], trials=1, retry_failed=retry_failed)
    assert [entry["task_id"] for entry in retained] == ["T002"]
    assert selected == str(requested.resolve())
    with pytest.raises(ValueError, match="not found"):
        batch_resume.validate_resume_args("  batch", retry_failed)


def test_validate_resume_args_rejects_blank_missing_or_file_path(tmp_path: Path) -> None:
    assert batch_resume.validate_resume_args(None, False) is None

    with pytest.raises(ValueError, match="non-empty"):
        batch_resume.validate_resume_args("   ", False)

    with pytest.raises(ValueError, match="not found"):
        batch_resume.validate_resume_args(str(tmp_path / "does_not_exist"), False)

    file_path = tmp_path / "not_a_dir.txt"
    file_path.write_text("hi", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        batch_resume.validate_resume_args(str(file_path), False)

    resolved = batch_resume.validate_resume_args(str(tmp_path), True)
    assert resolved == str(tmp_path.resolve())


# ---------------------------------------------------------------------------
# 2. write_batch_checkpoint & load_resume_state
# ---------------------------------------------------------------------------


def test_write_batch_checkpoint_emits_checkpoint_results_and_session_map(tmp_path: Path) -> None:
    trace_file = str(tmp_path / "t1.jsonl")
    archive_file = str(tmp_path / "sessions" / "t1.session.jsonl")
    entries = [
        _trial_entry("T001", 1, score=0.9, passed=True, trace_file=trace_file, session_archive_file=archive_file),
        _trial_entry("T002", 1, score=0.0, passed=False, error="agent failed: timeout"),
    ]
    task_meta = {
        "T001": {"task_name": "Task One", "difficulty": "easy"},
        "T002": {"task_name": "Task Two", "difficulty": "hard"},
    }

    ckpt_path = batch_resume.write_batch_checkpoint(
        tmp_path,
        entries,
        task_meta=task_meta,
        trials_per_task=1,
        chunk_size=2,
        n_chunks=1,
        web_real_warned_tasks={"T002"},
    )
    assert Path(ckpt_path).is_file()

    ckpt = json.loads((tmp_path / batch_resume.CHECKPOINT_FILENAME).read_text(encoding="utf-8"))
    assert ckpt["schema_version"] == 1
    assert ckpt["trials_per_task"] == 1
    assert ckpt["completed_runs"] == 2
    assert ckpt["selected_tasks"] == ["T001", "T002"]

    results = json.loads((tmp_path / "batch_results.json").read_text(encoding="utf-8"))
    by_id = {r["task_id"]: r for r in results}
    assert by_id["T001"]["avg_score"] == 0.9
    assert by_id["T001"]["avg_passed"] is True
    assert by_id["T002"]["error"] == "agent failed: timeout"
    assert by_id["T002"]["task_note"] == ["SERP_DEV_KEY not set — web_search returns empty results"]

    smap = json.loads((tmp_path / "session_map.json").read_text(encoding="utf-8"))
    assert len(smap["entries"]) == 1
    assert smap["entries"][0]["task_id"] == "T001"
    assert smap["entries"][0]["trace_file"] == "t1.jsonl"


@pytest.mark.parametrize("source", ["checkpoint", "old_checkpoint", "legacy"])
def test_relocated_batch_keeps_evidence_with_retained_trial(
    tmp_path: Path, source: str
) -> None:
    original = tmp_path / "original"
    resumed = tmp_path / "resumed"
    (original / "sessions").mkdir(parents=True)
    trace = original / "t1.jsonl"
    archive = original / "sessions" / "t1.session.jsonl"
    trace.write_text("local grade", encoding="utf-8")
    archive.write_text("local session", encoding="utf-8")
    entry = _trial_entry(
        "T001", 1, trace_file=str(trace), session_archive_file=str(archive)
    )
    entry["trial"]["session_origin_file"] = str(original / "source.jsonl")

    def publish(directory: Path, entries: list[dict[str, Any]]) -> None:
        batch_resume.write_batch_checkpoint(
            directory,
            entries,
            task_meta={"T001": {}},
            trials_per_task=1,
            chunk_size=1,
            n_chunks=1,
        )

    publish(original, [entry])
    checkpoint = original / batch_resume.CHECKPOINT_FILENAME
    if source == "checkpoint":
        # The checkpoint can be published before the session map.
        (original / "session_map.json").unlink()
        original.rename(resumed)
    else:
        if source == "legacy":
            checkpoint.unlink()
        else:
            saved = json.loads(checkpoint.read_text(encoding="utf-8"))
            saved.pop("trace_dir", None)
            batch_resume.atomic_write_json(checkpoint, saved)
        shutil.copytree(original, resumed)
        trace.write_text("different grade", encoding="utf-8")

    retained, pending = batch_resume.load_resume_state(resumed, ["T001"], 1)
    assert pending == {"T001": []}
    publish(resumed, retained)
    link = json.loads((resumed / "session_map.json").read_text(encoding="utf-8"))[
        "entries"
    ][0]
    assert (resumed / link["trace_file"]).read_text(encoding="utf-8") == "local grade"
    assert link["session_file"] == "sessions/t1.session.jsonl"
    assert link["original_session_path"] == entry["trial"]["session_origin_file"]
    results = json.loads((resumed / "batch_results.json").read_text(encoding="utf-8"))
    assert results[0]["trials"] == [
        {
            **entry["trial"],
            "trace_file": str(resumed / trace.name),
            "session_archive_file": str(resumed / "sessions" / archive.name),
        }
    ]


@pytest.mark.parametrize("source", ["checkpoint", "old_checkpoint", "legacy"])
def test_resume_batch_from_another_os(tmp_path: Path, source: str) -> None:
    previous = (
        PurePosixPath("/work/batch")
        if os.name == "nt"
        else PureWindowsPath("C:/work/batch")
    )
    trace = tmp_path / "t.jsonl"
    archive = tmp_path / "sessions" / "t.session.jsonl"
    trace.touch()
    archive.parent.mkdir()
    archive.touch()
    entry = _trial_entry(
        "T001",
        1,
        trace_file=str(previous / trace.name),
        session_archive_file=str(previous / "sessions" / archive.name),
    )
    origin = str(previous / "source.jsonl")
    entry["trial"]["session_origin_file"] = origin
    if source != "checkpoint":
        batch_resume.atomic_write_json(
            tmp_path / "session_map.json", {"trace_dir": str(previous)}
        )
    if source == "legacy":
        batch_resume.atomic_write_json(
            tmp_path / "batch_results.json",
            [{"task_id": "T001", "trials": [entry["trial"]]}],
        )
    else:
        checkpoint = {"schema_version": 1, "trials_per_task": 1, "entries": [entry]}
        if source == "checkpoint":
            checkpoint["trace_dir"] = str(previous)
        batch_resume.atomic_write_json(
            tmp_path / batch_resume.CHECKPOINT_FILENAME, checkpoint
        )

    retained, pending = batch_resume.load_resume_state(tmp_path, ["T001"], 1)
    assert pending == {"T001": []}
    assert retained[0]["trial"] == {
        **entry["trial"],
        "trace_file": str(trace),
        "session_archive_file": str(archive),
    }
    batch_resume.write_batch_checkpoint(
        tmp_path,
        retained,
        task_meta={"T001": {}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )
    link = json.loads((tmp_path / "session_map.json").read_text(encoding="utf-8"))[
        "entries"
    ][0]
    assert link["trace_file"] == trace.name
    assert link["session_file"] == "sessions/t.session.jsonl"
    assert link["original_session_path"] == origin


def test_resume_keeps_unverified_links_on_another_drive(tmp_path: Path) -> None:
    drive = "D:" if tmp_path.drive.upper() == "C:" else "C:"
    previous = PureWindowsPath(drive + "/work/batch")
    # The trace is external despite a matching basename. The archive is missing.
    (tmp_path / "t.jsonl").touch()
    trace = str(previous.parent / "other" / "t.jsonl")
    archive = str(previous / "sessions" / "missing.jsonl")
    entry = _trial_entry("T001", 1, trace_file=trace, session_archive_file=archive)
    batch_resume.atomic_write_json(
        tmp_path / batch_resume.CHECKPOINT_FILENAME,
        {
            "schema_version": 1,
            "trials_per_task": 1,
            "trace_dir": str(previous),
            "entries": [entry],
        },
    )
    retained, _ = batch_resume.load_resume_state(tmp_path, ["T001"], 1)
    assert retained[0]["trial"] == entry["trial"]
    batch_resume.write_batch_checkpoint(
        tmp_path,
        retained,
        task_meta={"T001": {}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )
    link = json.loads((tmp_path / "session_map.json").read_text(encoding="utf-8"))[
        "entries"
    ][0]
    assert link["trace_file"] == trace
    assert link["session_file"] == archive


@pytest.mark.parametrize("name", [r"extra\t.jsonl", "t.jsonl.", "测" * 120 + ".jsonl"])
def test_resume_skips_unrepresentable_names(tmp_path: Path, name: str) -> None:
    (tmp_path / "extra").mkdir()
    (tmp_path / "extra" / "t.jsonl").touch()
    (tmp_path / "t.jsonl").touch()
    # A backslash or trailing dot may alias a different local file on Windows.
    # A name written on NTFS may exceed the destination's byte limit on POSIX.
    previous = (
        PureWindowsPath("C:/batch")
        if name.startswith("测")
        else PurePosixPath("/batch")
    )
    trace = str(previous / name)
    entry = _trial_entry("T001", 1, trace_file=trace)
    batch_resume._relocate_evidence(tmp_path, str(previous), [entry])
    assert entry["trial"]["trace_file"] == trace


def test_session_map_preserves_a_sibling_with_the_same_prefix(tmp_path: Path) -> None:
    root = tmp_path / "batch"
    entry = _trial_entry("T001", 1, trace_file=str(tmp_path / "batch-old" / "t.jsonl"))
    link = batch_resume._build_session_map([entry], str(root))["entries"][0]
    assert link["trace_file"] == "../batch-old/t.jsonl"


@pytest.mark.parametrize("damaged_legacy_map", [False, True])
def test_relocation_skips_unverified_files(
    tmp_path: Path, damaged_legacy_map: bool
) -> None:
    original = tmp_path / "run"
    resumed = tmp_path / "copy"
    original.mkdir()
    entry = _trial_entry(
        "T001",
        1,
        trace_file=str(
            (original if damaged_legacy_map else tmp_path / "run-other") / "t1.jsonl"
        ),
        session_archive_file=str(original / "sessions" / "missing.jsonl"),
    )
    batch_resume.write_batch_checkpoint(
        original,
        [entry],
        task_meta={"T001": {}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )
    if damaged_legacy_map:
        (original / batch_resume.CHECKPOINT_FILENAME).unlink()
        (original / "session_map.json").write_text("{", encoding="utf-8")
    original.rename(resumed)
    (resumed / "t1.jsonl").touch()
    retained, _ = batch_resume.load_resume_state(resumed, ["T001"], 1)
    assert retained[0]["trial"] == entry["trial"]


def test_load_resume_state_default_keeps_errored_and_schedules_only_missing(tmp_path: Path) -> None:
    entries = [
        _trial_entry("T001", 1, score=0.9, passed=True),
        _trial_entry("T002", 1, score=0.0, passed=False, error="fixture missing: a.mp4"),
    ]
    batch_resume.write_batch_checkpoint(
        tmp_path,
        entries,
        task_meta={"T001": {}, "T002": {}, "T003": {}},
        trials_per_task=1,
        chunk_size=2,
        n_chunks=2,
    )

    retained, pending = batch_resume.load_resume_state(
        tmp_path, ["T001", "T002", "T003"], trials=1, retry_failed=False
    )
    assert {e["task_id"] for e in retained} == {"T001", "T002"}
    assert pending == {"T001": [], "T002": [], "T003": [1]}


def test_load_resume_state_retry_failed_preserves_low_score_and_retries_errors(tmp_path: Path) -> None:
    entries = [
        _trial_entry("T001", 1, score=0.25, passed=False, error=None),
        _trial_entry("T001", 2, score=0.0, passed=False, error="judge rate limit"),
        _trial_entry("T002", 1, score=0.95, passed=True, error=None),
    ]
    batch_resume.write_batch_checkpoint(
        tmp_path,
        entries,
        task_meta={"T001": {}, "T002": {}, "T003": {}},
        trials_per_task=2,
        chunk_size=2,
        n_chunks=2,
    )

    retained, pending = batch_resume.load_resume_state(
        tmp_path, ["T001", "T002", "T003"], trials=2, retry_failed=True
    )
    retained_keys = {(e["task_id"], e["trial"]["trial"]) for e in retained}
    assert retained_keys == {("T001", 1), ("T002", 1)}
    assert pending == {"T001": [2], "T002": [2], "T003": [1, 2]}


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("error", [[], {"reason": "timeout"}, False, 1])
def test_resume_rejects_non_text_trial_errors(
    tmp_path: Path, legacy: bool, error: Any
) -> None:
    entry = _trial_entry("T001", 1)
    entry["trial"]["error"] = error
    if legacy:
        path = tmp_path / "batch_results.json"
        payload = [{"task_id": "T001", "trials": [entry["trial"]]}]
    else:
        path = tmp_path / "batch_checkpoint.json"
        payload = {
            "schema_version": batch_resume.CHECKPOINT_SCHEMA_VERSION,
            "trials_per_task": 1,
            "entries": [entry],
        }
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="'error' for task 'T001'") as exc:
        batch_resume.load_resume_state(tmp_path, ["T001"], trials=1, retry_failed=True)
    assert path.name in str(exc.value)


@pytest.mark.parametrize("invalid", [None, 7, " "])
def test_resume_rejects_invalid_saved_sandbox_image(
    tmp_path: Path, invalid: Any
) -> None:
    entry = _trial_entry("T001", 1)
    entry["sandbox_image"] = invalid
    checkpoint = {"schema_version": 1, "trials_per_task": 1, "entries": [entry]}
    path = tmp_path / batch_resume.CHECKPOINT_FILENAME
    path.write_text(json.dumps(checkpoint), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid sandbox_image"):
        batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)


@pytest.mark.parametrize("kind", ["directory", "broken_link", "valid_link"])
def test_present_checkpoint_takes_precedence_over_stale_results(tmp_path: Path, kind: str) -> None:
    checkpoint = tmp_path / "batch_checkpoint.json"
    stale = _trial_entry("T001", 1, score=0.2, passed=False)
    batch_resume.atomic_write_json(
        tmp_path / "batch_results.json", [{"task_id": "T001", "trials": [stale["trial"]]}]
    )
    if kind == "directory":
        checkpoint.mkdir()
    else:
        checkpoint.symlink_to("saved.json")

    if kind == "valid_link":
        batch_resume.atomic_write_json(
            tmp_path / "saved.json",
            {"schema_version": 1, "trials_per_task": 1, "entries": [_trial_entry("T001", 1)]},
        )
        retained, pending = batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)
        assert retained[0]["trial"]["task_score"] == 0.85
        assert pending == {"T001": []}
    else:
        with pytest.raises(ValueError, match=r"batch_checkpoint\.json"):
            batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)


def test_load_resume_state_falls_back_to_legacy_batch_results_json(tmp_path: Path) -> None:
    legacy_results = [
        {
            "task_id": "T001",
            "trials": [_trial_entry("T001", 1, score=0.8, passed=True)["trial"]],
        },
        {
            "task_id": "T002",
            "trials": [_trial_entry("T002", 1, score=0.0, passed=False, error="agent crashed")["trial"]],
        },
    ]
    (tmp_path / "batch_results.json").write_text(
        json.dumps(legacy_results, indent=2), encoding="utf-8"
    )
    (tmp_path / "batch_summary.json").write_text(
        json.dumps({"trials_per_task": 1}), encoding="utf-8"
    )

    retained, pending = batch_resume.load_resume_state(
        tmp_path, ["T001", "T002", "T003"], trials=1, retry_failed=True
    )
    assert [(e["task_id"], e["trial"]["trial"]) for e in retained] == [("T001", 1)]
    assert pending == {"T001": [], "T002": [1], "T003": [1]}


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        (
            "batch_checkpoint.json",
            '{"schema_version":1,"trials_per_task":1,"entries":'
            '[{"task_id":"T001","trial":{"trial":1}}],"entries":[]}',
        ),
        (
            "batch_results.json",
            '[{"task_id":"T001","trials":[{"trial":1,"passed":false,"passed":true}]}]',
        ),
    ],
)
def test_resume_rejects_duplicate_json_fields(
    tmp_path: Path, filename: str, payload: str
) -> None:
    source = tmp_path / filename
    source.write_text(payload, encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate") as caught:
        batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)
    assert filename in str(caught.value)
    assert source.read_text(encoding="utf-8") == payload


@pytest.mark.parametrize("count", [0, 2, True, 1.0, "1", None])
def test_resume_rejects_inconsistent_completed_runs(tmp_path, count):
    path = tmp_path / batch_resume.CHECKPOINT_FILENAME
    payload = {
        "schema_version": 1, "trials_per_task": 1, "completed_runs": count,
        "entries": [_trial_entry("T001", 1)],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="completed_runs"):
        batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("other_task", [False, True])
@pytest.mark.parametrize("alias", ["same", "hardlink", "symlink"])
@pytest.mark.parametrize("field", ["trace_file", "session_archive_file"])
def test_resume_cannot_credit_the_same_file_twice(
    tmp_path: Path, legacy: bool, other_task: bool, alias: str, field: str
) -> None:
    previous = tmp_path / "old"
    folder = Path("sessions") if field == "session_archive_file" else Path()
    trace = tmp_path / folder / "T001_a.jsonl"
    trace.parent.mkdir(exist_ok=True)
    trace.write_text('{"type":"trace_start"}\n', encoding="utf-8")
    other = trace if alias == "same" else trace.with_name("T001_b.jsonl")
    if alias == "hardlink":
        other.hardlink_to(trace)
    elif alias == "symlink":
        other.symlink_to(trace.name)
    first = _trial_entry("T001", 1)
    second = _trial_entry("T002" if other_task else "T001", 1 if other_task else 2)
    first["trial"][field] = str(previous / folder / trace.name)
    second["trial"][field] = str(other)
    if legacy:
        batch_resume.atomic_write_json(tmp_path / "session_map.json", {"trace_dir": str(previous)})
        rows = [{"task_id": "T001", "trials": [first["trial"]]}]
        if other_task:
            rows.append({"task_id": "T002", "trials": [second["trial"]]})
        else:
            rows[0]["trials"].append(second["trial"])
        batch_resume.atomic_write_json(tmp_path / "batch_results.json", rows)
    else:
        batch_resume.atomic_write_json(
            tmp_path / batch_resume.CHECKPOINT_FILENAME,
            {
                "schema_version": 1,
                "trials_per_task": 2,
                "trace_dir": str(previous),
                "completed_runs": 2,
                "entries": [first, second],
            },
        )
    with pytest.raises(ValueError, match=f"{field}.*T001"):
        batch_resume.load_resume_state(tmp_path, ["T001", "T002"], 2)


@pytest.mark.parametrize("trace", ["T001_a.jsonl", "C:/runs/T001_a.jsonl"])
def test_repeated_trace_cannot_fill_a_second_slot(tmp_path: Path, trace: str) -> None:
    trials = [_trial_entry("T001", n, trace_file=trace)["trial"] for n in (1, 2)]
    batch_resume.atomic_write_json(
        tmp_path / "batch_results.json", [{"task_id": "T001", "trials": trials}]
    )
    with pytest.raises(ValueError, match="trace_file.*T001"):
        batch_resume.load_resume_state(tmp_path, ["T001"], 2)


def test_resume_keeps_distinct_files_with_identical_contents(tmp_path: Path) -> None:
    trials = []
    for number in (1, 2):
        trace = tmp_path / f"T001_{number}.jsonl"
        trace.write_text('{"type":"trace_start"}\n', encoding="utf-8")
        archive = tmp_path / "sessions" / f"T001_{number}.session.jsonl"
        archive.parent.mkdir(exist_ok=True)
        archive.write_text("{}\n", encoding="utf-8")
        row = _trial_entry("T001", number, trace_file=str(trace), session_archive_file=str(archive))["trial"]
        row["session_origin_file"] = "reused-worker-path.jsonl"
        trials.append(row)
    batch_resume.atomic_write_json(
        tmp_path / "batch_results.json", [{"task_id": "T001", "trials": trials}]
    )

    retained, pending = batch_resume.load_resume_state(tmp_path, ["T001"], 2)

    assert [entry["trial"] for entry in retained] == trials
    assert pending == {"T001": []}


def test_resume_checks_only_retained_trace_paths(tmp_path: Path) -> None:
    trace = str(tmp_path / "t.jsonl")
    other = str(tmp_path / "external" / "t.jsonl")
    entries = [
        _trial_entry("T001", 1, trace_file=trace),
        _trial_entry("T001", 2, trace_file=trace),
        _trial_entry("T001", 2, trace_file=other),
        _trial_entry("T001", 3, trace_file=trace, error="timeout"),
        _trial_entry("T001", 4),
        _trial_entry("T001", 5),
    ]
    batch_resume.atomic_write_json(
        tmp_path / batch_resume.CHECKPOINT_FILENAME,
        {"schema_version": 1, "trials_per_task": 5, "entries": entries},
    )
    retained, pending = batch_resume.load_resume_state(tmp_path, ["T001"], 5, retry_failed=True)
    assert [entry["trial"]["trace_file"] for entry in retained] == [trace, other, None, None]
    assert pending == {"T001": [3]}


def test_load_resume_state_deduplicates_keeping_latest_entry(tmp_path: Path) -> None:
    ckpt_payload = {
        "schema_version": 1,
        "trials_per_task": 1,
        "completed_runs": 2,
        "entries": [
            _trial_entry("T001", 1, score=0.0, passed=False, error="first failed"),
            _trial_entry("T001", 1, score=0.92, passed=True, error=None),
        ],
    }
    (tmp_path / batch_resume.CHECKPOINT_FILENAME).write_text(
        json.dumps(ckpt_payload), encoding="utf-8"
    )

    retained, pending = batch_resume.load_resume_state(
        tmp_path, ["T001"], trials=1, retry_failed=True
    )
    assert len(retained) == 1
    assert retained[0]["trial"]["task_score"] == 0.92
    assert retained[0]["trial"]["error"] is None
    assert pending == {"T001": []}


@pytest.mark.parametrize(
    ("setup_kind", "match"),
    [
        ("empty_dir", "No batch_checkpoint.json or batch_results.json"),
        ("corrupt_json", "Failed to read"),
        ("bad_schema", "unsupported schema_version"),
        ("trials_mismatch_ckpt", "Resume trial count mismatch"),
        ("trials_mismatch_summary", "Resume trial count mismatch"),
        ("bool_trial_num", "invalid trial number"),
        ("out_of_range_trial", "invalid trial number"),
        ("omitted_prior_task", "omits previously recorded task"),
        ("non_bool_passed", "boolean 'passed'"),
        ("null_task_score", "numeric 'task_score'"),
    ],
)
def test_load_resume_state_rejects_invalid_or_incompatible_state(
    tmp_path: Path, setup_kind: str, match: str
) -> None:
    if setup_kind == "corrupt_json":
        (tmp_path / batch_resume.CHECKPOINT_FILENAME).write_text("{broken", encoding="utf-8")
    elif setup_kind == "bad_schema":
        (tmp_path / batch_resume.CHECKPOINT_FILENAME).write_text(
            json.dumps({"schema_version": 99, "trials_per_task": 1, "entries": []}),
            encoding="utf-8",
        )
    elif setup_kind == "trials_mismatch_ckpt":
        (tmp_path / batch_resume.CHECKPOINT_FILENAME).write_text(
            json.dumps({"schema_version": 1, "trials_per_task": 3, "entries": []}),
            encoding="utf-8",
        )
    elif setup_kind == "trials_mismatch_summary":
        (tmp_path / "batch_results.json").write_text("[]", encoding="utf-8")
        (tmp_path / "batch_summary.json").write_text(
            json.dumps({"trials_per_task": 2}), encoding="utf-8"
        )
    elif setup_kind == "bool_trial_num":
        bad_entry = _trial_entry("T001", 1)
        bad_entry["trial"]["trial"] = True
        (tmp_path / batch_resume.CHECKPOINT_FILENAME).write_text(
            json.dumps({"schema_version": 1, "trials_per_task": 1, "entries": [bad_entry]}),
            encoding="utf-8",
        )
    elif setup_kind == "out_of_range_trial":
        bad_entry = _trial_entry("T001", 2)
        (tmp_path / batch_resume.CHECKPOINT_FILENAME).write_text(
            json.dumps({"schema_version": 1, "trials_per_task": 1, "entries": [bad_entry]}),
            encoding="utf-8",
        )
    elif setup_kind == "omitted_prior_task":
        (tmp_path / batch_resume.CHECKPOINT_FILENAME).write_text(
            json.dumps({
                "schema_version": 1,
                "trials_per_task": 1,
                "entries": [_trial_entry("T999_OTHER", 1)],
            }),
            encoding="utf-8",
        )
    elif setup_kind == "non_bool_passed":
        # A malformed string "false" is truthy and would inflate pass@k.
        bad_entry = _trial_entry("T001", 1, score=0.0, passed=False)
        bad_entry["trial"]["passed"] = "false"
        (tmp_path / batch_resume.CHECKPOINT_FILENAME).write_text(
            json.dumps({"schema_version": 1, "trials_per_task": 1, "entries": [bad_entry]}),
            encoding="utf-8",
        )
    elif setup_kind == "null_task_score":
        # A null task_score crashed average-score aggregation after a resume.
        bad_entry = _trial_entry("T001", 1, score=0.0, passed=False)
        bad_entry["trial"]["task_score"] = None
        (tmp_path / batch_resume.CHECKPOINT_FILENAME).write_text(
            json.dumps({"schema_version": 1, "trials_per_task": 1, "entries": [bad_entry]}),
            encoding="utf-8",
        )

    with pytest.raises(ValueError, match=match):
        batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)


def test_load_resume_state_rejects_malformed_outcome_does_not_overreject(tmp_path: Path) -> None:
    """A well-formed failing trial still loads and scores as a failure.

    Guards the new outcome validation against rejecting legitimate records whose
    ``passed`` is simply ``False`` and whose ``task_score`` is ``0.0``: such a
    trial must remain resumable and must publish ``pass_at_1 == 0.0`` rather
    than an inflated pass.
    """
    trial = _trial_entry("T001", 1, score=0.0, passed=False)["trial"]
    results = tmp_path / "batch_results.json"
    results.write_text(json.dumps([{"task_id": "T001", "trials": [trial]}]), encoding="utf-8")

    entries, pending = batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)
    assert pending == {"T001": []}
    batch_resume.write_batch_checkpoint(
        tmp_path, entries, task_meta={"T001": {}}, trials_per_task=1, chunk_size=1, n_chunks=1
    )
    published = json.loads(results.read_text(encoding="utf-8"))
    assert published[0]["pass_at_1"] == 0.0


# ---------------------------------------------------------------------------
# 3. CLI parsing & end-to-end mocked run_batch integration
# ---------------------------------------------------------------------------


def test_run_task_cli_parses_resume_from_and_retry_failed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def fake_run_batch(args, **kwargs):
        captured["resume_from"] = args.resume_from
        captured["retry_failed"] = args.retry_failed
        captured["trials"] = args.trials

    monkeypatch.setattr(batch_runner, "run_batch", fake_run_batch)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ce-runner",
            "batch",
            "--prefix",
            "T",
            "--trials",
            "2",
            "--resume-from",
            str(tmp_path),
            "--retry-failed",
        ],
    )
    run_task.main()
    assert captured == {"resume_from": str(tmp_path), "retry_failed": True, "trials": 2}


def _make_batch_args(
    tasks_root: Path,
    *,
    trials: int = 1,
    resume_from: str | None = None,
    retry_failed: bool = False,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        tasks_dir=str(tasks_root),
        tag=None,
        range=None,
        filter=None,
        prefix=None,
        tasks_file=None,
        tasks_string=None,
        parallel=1,
        grade_parallel=1,
        chunk_size=1,
        config=None,
        timeout=30,
        trials=trials,
        sandbox_image=None,
        trace_prefix="test",
        skip_preflight=True,
        resume_from=resume_from,
        retry_failed=retry_failed,
    )


def _patch_batch_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    executed_calls: list[tuple[str, int]],
    setup_chunks: list[list[str]],
    gateway_calls: list[str],
    score_by_call: dict[tuple[str, int], dict[str, Any]],
) -> None:
    monkeypatch.setattr(batch_runner, "require_valid_config", lambda *a, **kw: None)
    monkeypatch.setattr(batch_runner, "ensure_user_session_persistent", lambda: None)
    monkeypatch.setattr(batch_runner, "find_missing_fixtures", lambda dirs: {})
    monkeypatch.setattr(batch_runner, "cleanup_mock_services", lambda: None)
    monkeypatch.setattr(batch_runner, "kill_mcp_bridges", lambda *a, **kw: None)
    monkeypatch.setattr(batch_runner, "cleanup_parallel_workers", lambda *a, **kw: None)
    monkeypatch.setattr(batch_runner, "reap_orphan_agent_processes", lambda *a, **kw: None)
    monkeypatch.setattr(batch_runner, "stop_gateway", lambda *a, **kw: None)
    monkeypatch.setattr(batch_runner, "start_mock_services_with_offset", lambda *a, **kw: None)
    monkeypatch.setattr(batch_runner, "reset_services_with_offset", lambda *a, **kw: None)
    monkeypatch.setattr(batch_runner, "restart_gateway", lambda *a, **kw: True)
    monkeypatch.setattr(batch_runner.time, "sleep", lambda _s: None)

    def fake_check_gateway(_cfg):
        gateway_calls.append("check")
        return 18789

    monkeypatch.setattr(batch_runner, "check_gateway", fake_check_gateway)

    class _DummyRunner:
        def inject_files(self, *a, **kw):
            return 0

        def inject_grader_files(self, *a, **kw):
            return 0

    def fake_setup(chunk_tasks, parallel, cfg, sandbox_image=None):
        setup_chunks.append([Path(t).parent.name for t in chunk_tasks])
        slots = {}
        for idx, tyaml in enumerate(chunk_tasks):
            tid = batch_runner.load_task_yaml(tyaml)["task_id"]
            slots[tyaml] = {
                "task_id": tid,
                "agent_id": f"agent-{idx}",
                "port_offset": idx * 100,
                "sandbox_host_port": 9000 + idx,
                "sandbox_image": sandbox_image,
                "sandbox_url": f"http://127.0.0.1:{9000 + idx}",
                "sandbox_runner": _DummyRunner(),
                "task_def": {},
            }
        return {"task_slots": slots}

    monkeypatch.setattr(batch_runner, "setup_parallel_workers", fake_setup)

    from ce_runner import sandbox_helpers

    monkeypatch.setattr(sandbox_helpers, "start_sandbox_container", lambda **kw: "dummy-handle")
    monkeypatch.setattr(sandbox_helpers, "stop_sandbox_container", lambda _h: None)
    monkeypatch.setattr(batch_runner, "collect_env_snapshot", lambda *a, **kw: {})
    monkeypatch.setattr(batch_runner, "attach_local_grader_files", lambda *a, **kw: None)
    monkeypatch.setattr(batch_runner, "save_env_snapshot", lambda *a, **kw: "")
    monkeypatch.setattr(batch_runner, "fetch_audit_data", lambda *a, **kw: {})

    def fake_run_agent(session_id, task_yaml, timeout, agent_id=None):
        tid = batch_runner.load_task_yaml(task_yaml)["task_id"]
        # session_id format: claweval-<task_id>-t<trial>-...
        trial_part = session_id.split(f"{tid}-t", 1)[1].split("-", 1)[0]
        trial_num = int(trial_part)
        executed_calls.append((tid, trial_num))
        session_path = Path(task_yaml).parent / f"fake_{tid}_t{trial_num}.jsonl"
        session_path.write_text('{"type":"message"}\n', encoding="utf-8")
        return str(session_path)

    monkeypatch.setattr(batch_runner, "run_agent", fake_run_agent)

    def fake_grade(task_id, session_file, task_yaml, trace_dir, judge_config, *a, **kw):
        trial_part = Path(session_file).stem.split("_t", 1)[1].split("_", 1)[0]
        trial_num = int(trial_part)
        override = score_by_call.get((task_id, trial_num), {})
        return {
            "task_score": override.get("task_score", 0.9),
            "passed": override.get("passed", True),
            "completion": override.get("task_score", 0.9),
            "robustness": 1.0,
            "communication": 1.0,
            "safety": 1.0,
            "error": override.get("error"),
            "trace_file": os.path.join(trace_dir, f"{task_id}_t{trial_num}.trace.jsonl"),
            "session_archive_file": session_file,
            "session_origin_file": "",
        }

    monkeypatch.setattr(batch_runner, "convert_and_grade_sandbox", fake_grade)


@pytest.mark.parametrize("outcome", ["graded", "missing", "exception"])
def test_batch_checkpoint_is_resumable_after_wall_clock_moves_backward(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> None:
    tasks = tmp_path / "tasks"
    _make_task_dir(tasks, "T001", "T001")
    out = tmp_path / "traces"
    out.mkdir()
    executed = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=executed,
        setup_chunks=[],
        gateway_calls=[],
        score_by_call={},
    )
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(out))
    monkeypatch.setattr(batch_runner, "last_agent_error", lambda: None)
    monkeypatch.setattr("ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "unused"))
    wall, monotonic = 1000.0, 0.0
    monkeypatch.setattr(
        batch_runner,
        "time",
        types.SimpleNamespace(time=lambda: wall, monotonic=lambda: monotonic, sleep=lambda _: None),
    )
    original_agent = batch_runner.run_agent
    original_grade = batch_runner.convert_and_grade_sandbox

    def agent(*args, **kwargs):
        nonlocal wall, monotonic
        session = original_agent(*args, **kwargs)
        wall -= 60
        monotonic += 3.25
        if outcome == "exception":
            raise RuntimeError("agent failed")
        return None if outcome == "missing" else session

    def grade(*args, **kwargs):
        nonlocal monotonic
        monotonic += 1.5
        return original_grade(*args, **kwargs)

    monkeypatch.setattr(batch_runner, "run_agent", agent)
    monkeypatch.setattr(batch_runner, "convert_and_grade_sandbox", grade)
    for resume_from in (None, str(out)):
        batch_runner.run_batch(
            _make_batch_args(tasks, trials=1, resume_from=resume_from),
            lambda _: {"api_key": "k", "base_url": "u", "model": "m"},
            lambda _: {"api_key": "k", "base_url": "u", "model_id": "m"},
            lambda _: {},
            run_task.discover_tasks,
        )
        saved, pending = batch_resume.load_resume_state(out, ["T001"], 1)
        assert pending == {"T001": []}
        assert saved[0]["trial"]["wall_time_s"] == (4.75 if outcome == "graded" else 3.25)
        assert bool(saved[0]["trial"]["error"]) == (outcome != "graded")
        assert executed == [("T001", 1)]


@pytest.mark.parametrize(
    "stage",
    [
        "inject_sandbox_files",
        "save_env_snapshot",
        "fetch_audit_data",
        "convert_and_grade_sandbox",
        "agent",
    ],
)
def test_completed_session_survives_next_trial_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stage: str
) -> None:
    tasks = tmp_path / "tasks"
    _make_task_dir(tasks, "T001", "T001")
    out = tmp_path / "traces"
    active = tmp_path / "worker"
    active.mkdir()
    out.mkdir()
    _patch_batch_env(
        monkeypatch,
        executed_calls=[],
        setup_chunks=[],
        gateway_calls=[],
        score_by_call={},
    )
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(out))
    monkeypatch.setattr("ce_runner._common._agent_sessions_dir", lambda _: str(active))
    sessions = []

    def agent(session_id, *args, **kwargs):
        sessions.append(session_id)
        if stage == "agent" and len(sessions) == 1:
            raise RuntimeError("agent failed")
        path = active / "current.jsonl"
        assert not path.exists()
        path.write_text(json.dumps({"id": session_id}), encoding="utf-8")
        return str(path)

    monkeypatch.setattr(batch_runner, "run_agent", agent)
    if stage != "agent":
        original = getattr(batch_runner, stage)

        def fail_first(*args, **kwargs):
            if stage == "convert_and_grade_sandbox":
                # Grading can start after both trials have left the worker.
                if "_t1_" in Path(args[1]).name:
                    raise RuntimeError("conversion failed")
            elif len(sessions) == 1 and (
                stage != "inject_sandbox_files" or kwargs.get("grader")
            ):
                raise OSError("grader preparation failed")
            return original(*args, **kwargs)

        monkeypatch.setattr(batch_runner, stage, fail_first)

    batch_runner.run_batch(
        _make_batch_args(tasks, trials=2),
        lambda _: {"api_key": "k", "base_url": "u", "model": "m"},
        lambda _: {"api_key": "k", "base_url": "u", "model_id": "m"},
        lambda _: {},
        run_task.discover_tasks,
    )
    saved, pending = batch_resume.load_resume_state(out, ["T001"], 2)
    first, second = sorted((e["trial"] for e in saved), key=lambda t: t["trial"])
    assert first["error"] and not first.get("trace_file")
    assert second["passed"] and not pending["T001"]
    assert batch_resume.load_resume_state(out, ["T001"], 2, retry_failed=True)[1] == {
        "T001": [1]
    }

    mapping = json.loads((out / "session_map.json").read_text(encoding="utf-8"))
    entries = {e["trial"]: e for e in mapping["entries"]}
    assert set(entries) == ({2} if stage == "agent" else {1, 2})
    for trial, entry in entries.items():
        archive = out / entry["session_file"]
        assert archive == Path((first, second)[trial - 1]["session_archive_file"])
        assert (
            json.loads(archive.read_text(encoding="utf-8"))["id"]
            == entry["session_id"]
            == sessions[trial - 1]
        )


def test_incomplete_checkpoint_cannot_replace_a_published_grade(tmp_path, monkeypatch, capsys):
    tasks = tmp_path / "tasks"
    trace = tmp_path / "trace"
    trace.mkdir()
    ids = ("T001", "T002")
    for tid in ids:
        _make_task_dir(tasks, tid, tid)
    batch_resume.write_batch_checkpoint(
        trace, [_trial_entry(tid, 1, score=0.9, passed=True) for tid in ids],
        task_meta={tid: {} for tid in ids}, trials_per_task=1, chunk_size=1, n_chunks=2,
    )
    checkpoint = trace / batch_resume.CHECKPOINT_FILENAME
    data = json.loads(checkpoint.read_bytes())
    data["entries"].pop()
    checkpoint.write_text(json.dumps(data), encoding="utf-8")
    saved = {p: p.read_bytes() for p in trace.glob("*.json")}
    calls = []
    _patch_batch_env(
        monkeypatch, executed_calls=calls, setup_chunks=calls, gateway_calls=calls,
        score_by_call={("T002", 1): {"task_score": 0.0, "passed": False}},
    )
    with pytest.raises(SystemExit) as exc:
        batch_runner.run_batch(
            _make_batch_args(tasks, resume_from=str(trace)),
            lambda _: {"model": "m", "base_url": "u", "api_key": "k"},
            lambda _: {"model_id": "m", "base_url": "u"},
            lambda _: {}, run_task.discover_tasks,
        )
    assert exc.value.code == 1
    assert "completed_runs" in capsys.readouterr().out
    assert calls == []
    assert {p: p.read_bytes() for p in trace.glob("*.json")} == saved


@pytest.mark.parametrize("fail_last_map", [False, True])
def test_batch_only_republishes_an_incomplete_final_checkpoint(tmp_path, monkeypatch, fail_last_map):
    tasks = tmp_path / "tasks"
    trace = tmp_path / "run"
    trace.mkdir()
    for task_id in ("T001", "T002"):
        _make_task_dir(tasks, task_id, task_id)
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(trace))
    _patch_batch_env(
        monkeypatch, executed_calls=[], setup_chunks=[], gateway_calls=[], score_by_call={},
    )
    publish = batch_resume.atomic_write_json
    files = [batch_resume.CHECKPOINT_FILENAME, "batch_results.json", "session_map.json"]
    writes = []

    def record(path, payload, **kwargs):
        name = Path(path).name
        if name in files or name == "batch_summary.json":
            writes.append(name)
        if fail_last_map and name == "session_map.json" and writes.count(name) == 2:
            raise OSError("interrupted final map")
        publish(path, payload, **kwargs)

    monkeypatch.setattr(batch_resume, "atomic_write_json", record)
    monkeypatch.setattr(batch_runner, "atomic_write_json", record)
    batch_runner.run_batch(
        _make_batch_args(tasks, trials=2),
        get_judge_config=lambda _: {"model": "m", "base_url": "u"},
        get_model_config=lambda _: {"model_id": "m", "base_url": "u"},
        get_user_agent_config=lambda _: {},
        discover_tasks=run_task.discover_tasks,
    )

    assert writes == files * (3 if fail_last_map else 2) + ["batch_summary.json"]
    assert json.loads((trace / files[0]).read_bytes())["completed_runs"] == 4
    assert len(json.loads((trace / files[1]).read_bytes())) == 2
    assert len(json.loads((trace / files[2]).read_bytes())["entries"]) == 4
    assert json.loads((trace / "batch_summary.json").read_bytes())["tasks"] == 2


def test_run_batch_resume_executes_only_remaining_tasks_and_merges_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tasks_root = tmp_path / "tasks"
    _make_task_dir(tasks_root, "T001_alpha", "T001_alpha")
    _make_task_dir(tasks_root, "T002_beta", "T002_beta")

    resume_dir = tmp_path / "trace_resume"
    resume_dir.mkdir()
    batch_resume.write_batch_checkpoint(
        resume_dir,
        [_trial_entry("T001_alpha", 1, score=0.8, passed=True)],
        task_meta={"T001_alpha": {"task_name": "Name T001_alpha", "difficulty": "medium"}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )

    executed: list[tuple[str, int]] = []
    setup_chunks: list[list[str]] = []
    gateway_calls: list[str] = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=executed,
        setup_chunks=setup_chunks,
        gateway_calls=gateway_calls,
        score_by_call={("T002_beta", 1): {"task_score": 1.0, "passed": True}},
    )

    args = _make_batch_args(tasks_root, trials=1, resume_from=str(resume_dir))
    batch_runner.run_batch(
        args,
        get_judge_config=lambda _c: {"api_key": "k", "base_url": "u", "model": "m"},
        get_model_config=lambda _c: {"api_key": "k", "base_url": "u", "model_id": "m"},
        get_user_agent_config=lambda _c: {},
        discover_tasks=run_task.discover_tasks,
    )

    assert executed == [("T002_beta", 1)]
    assert setup_chunks == [["T002_beta"]]
    assert gateway_calls == ["check"]

    results = json.loads((resume_dir / "batch_results.json").read_text(encoding="utf-8"))
    by_id = {r["task_id"]: r for r in results}
    assert set(by_id) == {"T001_alpha", "T002_beta"}
    assert by_id["T001_alpha"]["avg_score"] == 0.8
    assert by_id["T002_beta"]["avg_score"] == 1.0

    summary = json.loads((resume_dir / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary["tasks"] == 2
    assert summary["avg_score"] == 0.9
    assert summary["errored"] == 0


@pytest.mark.parametrize("missing_failed_time", [False, True])
def test_run_batch_retry_failed_reruns_only_errored_trial_in_multi_trial_batch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing_failed_time: bool
) -> None:
    tasks_root = tmp_path / "tasks"
    _make_task_dir(tasks_root, "T001_alpha", "T001_alpha")

    resume_dir = tmp_path / "trace_retry"
    resume_dir.mkdir()
    failed = _trial_entry("T001_alpha", 2, score=0.0, passed=False, error="judge timeout")
    # Discarded trials do not contribute evidence to the new session map.
    failed["trial"]["trace_file"] = []
    if missing_failed_time:
        del failed["trial"]["wall_time_s"]
    batch_resume.write_batch_checkpoint(
        resume_dir,
        [
            _trial_entry("T001_alpha", 1, score=0.4, passed=False, error=None),
            failed,
        ],
        task_meta={"T001_alpha": {"task_name": "Name T001_alpha", "difficulty": "medium"}},
        trials_per_task=2,
        chunk_size=1,
        n_chunks=1,
    )

    executed: list[tuple[str, int]] = []
    setup_chunks: list[list[str]] = []
    gateway_calls: list[str] = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=executed,
        setup_chunks=setup_chunks,
        gateway_calls=gateway_calls,
        score_by_call={("T001_alpha", 2): {"task_score": 1.0, "passed": True}},
    )

    args = _make_batch_args(
        tasks_root, trials=2, resume_from=str(resume_dir), retry_failed=True
    )
    batch_runner.run_batch(
        args,
        get_judge_config=lambda _c: {"api_key": "k", "base_url": "u", "model": "m"},
        get_model_config=lambda _c: {"api_key": "k", "base_url": "u", "model_id": "m"},
        get_user_agent_config=lambda _c: {},
        discover_tasks=run_task.discover_tasks,
    )

    assert executed == [("T001_alpha", 2)]
    results = json.loads((resume_dir / "batch_results.json").read_text(encoding="utf-8"))
    assert len(results) == 1
    assert [t["trial"] for t in results[0]["trials"]] == [1, 2]
    assert [t["task_score"] for t in results[0]["trials"]] == [0.4, 1.0]
    assert results[0]["avg_score"] == 0.7
    assert results[0]["error"] is None


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("trace_file", ["bad.jsonl"]),
        ("session_archive_file", 42),
        ("trace_file", False),
        ("session_archive_file", {}),
        ("wall_time_s", None),
        ("wall_time_s", ...),
        ("wall_time_s", -1),
        ("wall_time_s", True),
        ("wall_time_s", float("nan")),
        ("wall_time_s", 10**400),
        ("completion", None),
        ("robustness", "0.9"),
        ("communication", False),
        ("safety", float("inf")),
        ("passed", ...),
        ("task_score", ...),
    ],
)
def test_invalid_retained_trial_stops_before_pending_work(
    tmp_path, monkeypatch, capsys, field, value, legacy
):
    tasks = tmp_path / "tasks"
    for tid in ("T001", "T002"):
        _make_task_dir(tasks, tid, tid)
    trace = tmp_path / "trace"
    trace.mkdir()
    entry = _trial_entry("T001", 1)
    if value is ...:
        del entry["trial"][field]
    else:
        entry["trial"][field] = value
    if legacy:
        checkpoint = trace / "batch_results.json"
        original = json.dumps([{"task_id": "T001", "trials": [entry["trial"]]}])
    else:
        checkpoint = trace / batch_resume.CHECKPOINT_FILENAME
        original = json.dumps({"schema_version": 1, "trials_per_task": 1, "entries": [entry]})
    checkpoint.write_text(original, encoding="utf-8")
    calls = []
    _patch_batch_env(
        monkeypatch, executed_calls=calls, setup_chunks=calls,
        gateway_calls=calls, score_by_call={("T002", 1): {"task_score": 1.0, "passed": True}},
    )
    with pytest.raises(SystemExit) as exc:
        batch_runner.run_batch(
            _make_batch_args(tasks, resume_from=str(trace)),
            get_judge_config=lambda _: {"api_key": "k", "base_url": "u", "model": "m"},
            get_model_config=lambda _: {"api_key": "k", "base_url": "u", "model_id": "m"},
            get_user_agent_config=lambda _: {},
            discover_tasks=run_task.discover_tasks,
        )
    assert exc.value.code == 1
    assert calls == []
    assert checkpoint.read_text(encoding="utf-8") == original
    assert list(trace.glob("*.json")) == [checkpoint]
    output = capsys.readouterr().out
    assert "T001" in output and field in output


def test_run_batch_already_complete_resume_skips_gateway_and_containers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tasks_root = tmp_path / "tasks"
    _make_task_dir(tasks_root, "T001_done", "T001_done")

    resume_dir = tmp_path / "trace_complete"
    resume_dir.mkdir()
    done = _trial_entry("T001_done", 1, score=0.95, passed=True, trace_file="")
    del done["trial"]["session_archive_file"]
    batch_resume.write_batch_checkpoint(
        resume_dir,
        [done],
        task_meta={"T001_done": {"task_name": "Name T001_done", "difficulty": "easy"}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )

    executed: list[tuple[str, int]] = []
    setup_chunks: list[list[str]] = []
    gateway_calls: list[str] = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=executed,
        setup_chunks=setup_chunks,
        gateway_calls=gateway_calls,
        score_by_call={},
    )

    args = _make_batch_args(tasks_root, trials=1, resume_from=str(resume_dir))
    batch_runner.run_batch(
        args,
        get_judge_config=lambda _c: {"api_key": "k", "base_url": "u", "model": "m"},
        get_model_config=lambda _c: {"api_key": "k", "base_url": "u", "model_id": "m"},
        get_user_agent_config=lambda _c: {},
        discover_tasks=run_task.discover_tasks,
    )

    assert executed == []
    assert setup_chunks == []
    assert gateway_calls == []
    summary = json.loads((resume_dir / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary["tasks"] == 1
    assert summary["avg_score"] == 0.95


@pytest.mark.parametrize(
    "target",
    [
        "batch_checkpoint.json",
        "batch_results.json",
        "session_map.json",
        "batch_summary.json",
    ],
)
def test_final_write_failure_preserves_published_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, target: str
) -> None:
    """A failed resume must not truncate the last readable file or claim success."""
    tasks = tmp_path / "tasks"
    trace = tmp_path / "run"
    _make_task_dir(tasks, "T001", "T001")
    entry = _trial_entry("T001", 1, trace_file=str(trace / "trace.jsonl"))
    batch_resume.write_batch_checkpoint(
        trace,
        [entry],
        task_meta={"T001": {}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )
    summary = trace / "batch_summary.json"
    summary.write_text('{"tasks": 1}', encoding="utf-8")
    previous = (trace / target).read_bytes()
    _patch_batch_env(
        monkeypatch,
        executed_calls=[],
        setup_chunks=[],
        gateway_calls=[],
        score_by_call={},
    )
    messages: list[str] = []
    monkeypatch.setattr(batch_runner, "log", messages.append)
    dump = json.dump

    def short_write(payload: Any, stream: Any, **kwargs: Any) -> None:
        name = Path(stream.name).name
        if name == target or name.startswith(f".{target}."):
            stream.write('{"incomplete":')
            raise OSError("disk full")
        dump(payload, stream, **kwargs)

    monkeypatch.setattr(json, "dump", short_write)
    with pytest.raises(OSError, match="disk full"):
        batch_runner.run_batch(
            _make_batch_args(tasks, trials=1, resume_from=str(trace)),
            get_judge_config=lambda _: {"model": "m", "base_url": "u"},
            get_model_config=lambda _: {"model_id": "m", "base_url": "u"},
            get_user_agent_config=lambda _: {},
            discover_tasks=run_task.discover_tasks,
        )

    assert (trace / target).read_bytes() == previous
    assert json.loads(summary.read_bytes()) == {"tasks": 1}
    assert not any("BATCH COMPLETE" in line for line in messages)
    assert not list(trace.glob(".*.tmp"))


def test_run_batch_exits_before_gateway_when_retry_failed_without_resume_from(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tasks_root = tmp_path / "tasks"
    _make_task_dir(tasks_root, "T001_a", "T001_a")

    gateway_calls: list[str] = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=[],
        setup_chunks=[],
        gateway_calls=gateway_calls,
        score_by_call={},
    )

    args = _make_batch_args(tasks_root, trials=1, resume_from=None, retry_failed=True)
    with pytest.raises(SystemExit) as exc:
        batch_runner.run_batch(
            args,
            get_judge_config=lambda _c: {"api_key": "k", "base_url": "u", "model": "m"},
            get_model_config=lambda _c: {"api_key": "k", "base_url": "u", "model_id": "m"},
            get_user_agent_config=lambda _c: {},
            discover_tasks=run_task.discover_tasks,
        )
    assert exc.value.code == 1
    assert gateway_calls == []


def test_load_resume_state_reads_utf8_bom_legacy_results(tmp_path: Path) -> None:
    legacy_results = [
        {
            "task_id": "T001",
            "trials": [_trial_entry("T001", 1, score=0.88, passed=True)["trial"]],
        }
    ]
    (tmp_path / "batch_results.json").write_bytes(
        b"\xef\xbb\xbf" + json.dumps(legacy_results).encode("utf-8")
    )

    retained, pending = batch_resume.load_resume_state(
        tmp_path, ["T001", "T002"], trials=1, retry_failed=False
    )
    assert [(e["task_id"], e["trial"]["trial"]) for e in retained] == [("T001", 1)]
    assert pending == {"T001": [], "T002": [1]}


def test_run_batch_exits_before_gateway_when_resume_dir_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tasks_root = tmp_path / "tasks"
    _make_task_dir(tasks_root, "T001_a", "T001_a")

    gateway_calls: list[str] = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=[],
        setup_chunks=[],
        gateway_calls=gateway_calls,
        score_by_call={},
    )

    args = _make_batch_args(
        tasks_root, trials=1, resume_from=str(tmp_path / "no_such_dir")
    )
    with pytest.raises(SystemExit) as exc:
        batch_runner.run_batch(
            args,
            get_judge_config=lambda _c: {"api_key": "k", "base_url": "u", "model": "m"},
            get_model_config=lambda _c: {"api_key": "k", "base_url": "u", "model_id": "m"},
            get_user_agent_config=lambda _c: {},
            discover_tasks=run_task.discover_tasks,
        )
    assert exc.value.code == 1
    assert gateway_calls == []


def test_run_batch_missing_fixtures_check_only_inspects_pending_tasks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tasks_root = tmp_path / "tasks"
    _make_task_dir(tasks_root, "T001_done", "T001_done")
    _make_task_dir(tasks_root, "T002_todo", "T002_todo")

    resume_dir = tmp_path / "trace_partial"
    resume_dir.mkdir()
    batch_resume.write_batch_checkpoint(
        resume_dir,
        [_trial_entry("T001_done", 1, score=0.9, passed=True)],
        task_meta={"T001_done": {"task_name": "Name T001_done", "difficulty": "medium"}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )

    executed: list[tuple[str, int]] = []
    setup_chunks: list[list[str]] = []
    gateway_calls: list[str] = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=executed,
        setup_chunks=setup_chunks,
        gateway_calls=gateway_calls,
        score_by_call={("T002_todo", 1): {"task_score": 0.85, "passed": True}},
    )
    inspected_dirs: list[str] = []
    monkeypatch.setattr(
        batch_runner,
        "find_missing_fixtures",
        lambda dirs: (inspected_dirs.extend(dirs) or {}),
    )

    args = _make_batch_args(tasks_root, trials=1, resume_from=str(resume_dir))
    batch_runner.run_batch(
        args,
        get_judge_config=lambda _c: {"api_key": "k", "base_url": "u", "model": "m"},
        get_model_config=lambda _c: {"api_key": "k", "base_url": "u", "model_id": "m"},
        get_user_agent_config=lambda _c: {},
        discover_tasks=run_task.discover_tasks,
    )

    assert [Path(d).name for d in inspected_dirs] == ["T002_todo"]
    assert executed == [("T002_todo", 1)]


@pytest.mark.parametrize(
    ("interrupt_at", "saved", "missing", "retry"),
    [
        ("cleanup", [1, 2, 3], [], [2]),
        ("submission", [1], [2, 3], [2, 3]),
        ("worker", [1, 3], [2], [2]),
    ],
)
def test_interrupted_batch_keeps_drained_grades_for_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interrupt_at: str,
    saved: list[int],
    missing: list[int],
    retry: list[int],
) -> None:
    tasks = tmp_path / "tasks"
    _make_task_dir(tasks, "T001", "T001")
    out = tmp_path / "traces"
    out.mkdir()
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(out))
    executed: list[tuple[str, int]] = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=executed,
        setup_chunks=[],
        gateway_calls=[],
        score_by_call={("T001", 1): {"passed": False, "task_score": 0.0}},
    )
    grade = batch_runner.convert_and_grade_sandbox
    release = threading.Event()
    calls = 0

    def delayed(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        assert release.wait(timeout=10)
        calls += 1
        if calls == 2:
            if interrupt_at == "worker":
                raise SystemExit("worker stopped")
            raise RuntimeError("grader offline")
        return {**grade(*args, **kwargs), "input_tokens": 12, "output_tokens": 4}

    def interrupt() -> None:
        release.set()
        raise KeyboardInterrupt("stop batch")

    def on_log(line: str) -> None:
        if ">> grading T001 trial 1" in line:
            interrupt()

    args = _make_batch_args(tasks, trials=3)

    def run() -> None:
        batch_runner.run_batch(
            args,
            lambda _: {"model": "m", "base_url": "unused"},
            lambda _: {"model_id": "m", "base_url": "unused"},
            lambda _: {},
            run_task.discover_tasks,
        )

    with monkeypatch.context() as ctx:
        ctx.setattr(batch_runner, "convert_and_grade_sandbox", delayed)
        if interrupt_at == "submission":
            ctx.setattr(batch_runner, "log", on_log)
        else:
            ctx.setattr(
                batch_runner, "kill_mcp_bridges", lambda *a: interrupt() if a else None
            )
        with pytest.raises(KeyboardInterrupt, match="stop batch"):
            run()

    # A single grading worker drains queued submissions in order on shutdown.
    count = 1 if interrupt_at == "submission" else 3
    assert calls == count
    ckpt = json.loads(
        (out / batch_resume.CHECKPOINT_FILENAME).read_text(encoding="utf-8")
    )
    assert ckpt["completed_runs"] == len(ckpt["entries"]) == len(saved)
    (report,) = json.loads((out / "batch_results.json").read_text(encoding="utf-8"))
    trials = report["trials"]
    assert [trial["trial"] for trial in trials] == saved
    assert trials[0]["task_score"] == 0.0 and not trials[0]["error"]
    assert trials[0]["input_tokens"] == 12 and trials[0]["output_tokens"] == 4
    session_map = json.loads((out / "session_map.json").read_text(encoding="utf-8"))
    assert [e["trial"] for e in session_map["entries"]] == saved
    assert [e["trial"] for e in session_map["entries"] if e["trace_file"]] == (
        [1] if count == 1 else [1, 3]
    )
    if 2 in saved:
        assert trials[1]["error"] == "grader offline"
        assert (out / session_map["entries"][1]["session_file"]).is_file()
    if 3 in saved:
        assert trials[-1]["passed"]

    _, pending = batch_resume.load_resume_state(out, ["T001"], 3)
    assert pending["T001"] == missing
    args.resume_from = str(out)
    args.retry_failed = True
    executed.clear()
    run()
    assert executed == [("T001", trial) for trial in retry]


@pytest.mark.parametrize("skip_cleanup_agent_dirs", [None, True])
def test_run_batch_persists_incremental_checkpoint_after_chunk_before_crash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, skip_cleanup_agent_dirs: bool | None
) -> None:
    exit_hooks = []
    monkeypatch.setattr(
        batch_runner,
        "atexit",
        types.SimpleNamespace(register=exit_hooks.append, unregister=exit_hooks.remove),
    )

    def sweep_threads():
        return {t for t in threading.enumerate() if t.name == "orphan-sweep"}

    original_sweeps = sweep_threads()
    tasks_root = tmp_path / "tasks"
    _make_task_dir(tasks_root, "T001_first", "T001_first")
    _make_task_dir(tasks_root, "T002_second", "T002_second")

    trace_out = tmp_path / "trace_crash"
    trace_out.mkdir()
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _prefix: str(trace_out))

    executed: list[tuple[str, int]] = []
    setup_chunks: list[list[str]] = []
    gateway_calls: list[str] = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=executed,
        setup_chunks=setup_chunks,
        gateway_calls=gateway_calls,
        score_by_call={("T001_first", 1): {"task_score": 0.9, "passed": True}},
    )

    cleaned = []
    cleanup_flags: list[bool] = []

    def record_cleanup(_config, setup, **kwargs):
        cleaned.extend(slot["task_id"] for slot in setup["task_slots"].values())
        cleanup_flags.append(kwargs.get("skip_dirs"))

    monkeypatch.setattr(batch_runner, "cleanup_parallel_workers", record_cleanup)
    restart_calls = {"count": 0}

    def flaky_restart(*_a, **_kw):
        restart_calls["count"] += 1
        if restart_calls["count"] == 2:
            raise RuntimeError("gateway crashed on chunk 2")
        return True

    monkeypatch.setattr(batch_runner, "restart_gateway", flaky_restart)

    config_path = None
    if skip_cleanup_agent_dirs is not None:
        cfg_yaml = tmp_path / "config.yaml"
        cfg_yaml.write_text(
            "runner:\n  skip_cleanup_agent_dirs: true\njudge: null\nmodel: null\n",
            encoding="utf-8",
        )
        config_path = str(cfg_yaml)
    expected_skip_dirs = bool(skip_cleanup_agent_dirs)

    args = _make_batch_args(tasks_root, trials=1)
    args.config = config_path
    with pytest.raises(SystemExit) as exc:
        batch_runner.run_batch(
            args,
            get_judge_config=lambda _c: {"api_key": "k", "base_url": "u", "model": "m"},
            get_model_config=lambda _c: {"api_key": "k", "base_url": "u", "model_id": "m"},
            get_user_agent_config=lambda _c: {},
            discover_tasks=run_task.discover_tasks,
        )
    assert exc.value.code == 1
    assert executed == [("T001_first", 1)]

    assert cleaned == ["T001_first", "T002_second"]
    assert cleanup_flags == [expected_skip_dirs, expected_skip_dirs]
    assert not exit_hooks
    assert sweep_threads() == original_sweeps

    # Chunk 1 progress was persisted atomically before chunk 2 failed
    ckpt = json.loads((trace_out / batch_resume.CHECKPOINT_FILENAME).read_text(encoding="utf-8"))
    assert ckpt["completed_runs"] == 1
    assert ckpt["entries"][0]["task_id"] == "T001_first"

    # Resuming from the crashed directory finishes only chunk 2
    monkeypatch.setattr(batch_runner, "restart_gateway", lambda *_a, **_kw: True)
    resume_args = _make_batch_args(tasks_root, trials=1, resume_from=str(trace_out))
    resume_args.config = config_path
    batch_runner.run_batch(
        resume_args,
        get_judge_config=lambda _c: {"api_key": "k", "base_url": "u", "model": "m"},
        get_model_config=lambda _c: {"api_key": "k", "base_url": "u", "model_id": "m"},
        get_user_agent_config=lambda _c: {},
        discover_tasks=run_task.discover_tasks,
    )
    assert executed == [("T001_first", 1), ("T002_second", 1)]
    summary = json.loads((trace_out / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary["tasks"] == 2

    # Process exit must not replace the resumed reports with the first chunk.
    def reports():
        return {path.name: path.read_bytes() for path in trace_out.glob("*.json")}

    published = reports()
    for cleanup in reversed(exit_hooks):
        cleanup()
    assert reports() == published
    assert not exit_hooks
    assert cleaned == ["T001_first", "T002_second", "T002_second"]
    assert sweep_threads() == original_sweeps


@pytest.mark.parametrize("change", ["tool", "comment", "removed", "oracle", "order"])
def test_manifest_changes_while_waiting_for_grader(tmp_path, monkeypatch, change):
    tasks = tmp_path / "tasks"
    manifest = _make_task_dir(tasks, "T001", "T001") / "task.yaml"
    oracle = manifest.parent / "fixtures" / "oracle.json"
    if change == "oracle":
        oracle.parent.mkdir()
        oracle.write_bytes(b'{"canonical_answer":"one"}')
    original = manifest.read_text(encoding="utf-8") + (
        "tools: [{name: read, input_schema: {properties: {user: {}, date: {}}}}]\n"
    )
    manifest.write_text(original, encoding="utf-8")
    out = tmp_path / "traces"
    out.mkdir()
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(out))
    calls = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=calls,
        setup_chunks=[],
        gateway_calls=[],
        score_by_call={},
    )
    grade = batch_runner.convert_and_grade_sandbox
    queued = threading.Event()
    graded = []

    def grade_first(*args, **kwargs):
        result = grade(*args, **kwargs)
        graded.append(args[0])
        if len(graded) == 1:
            # A single worker holds the first result until both jobs are queued.
            assert queued.wait(timeout=10)
            if change == "removed":
                manifest.unlink()
            elif change == "oracle":
                oracle.write_bytes(b'{"canonical_answer":"two"}')
            elif change == "order":
                manifest.write_text(
                    original.replace("user: {}, date: {}", "date: {}, user: {}"),
                    encoding="utf-8",
                )
            else:
                text = (
                    original.replace("name: read", "name: list")
                    if change == "tool"
                    else "# note\n" + original
                )
                manifest.write_text(text, encoding="utf-8")
        return result

    def run(resume=False):
        batch_runner.run_batch(
            _make_batch_args(
                tasks,
                trials=2,
                resume_from=str(out) if resume else None,
                retry_failed=resume,
            ),
            lambda _: {"model": "m", "base_url": "unused"},
            lambda _: {"model_id": "m", "base_url": "unused"},
            lambda _: {},
            run_task.discover_tasks,
        )
        return json.loads((out / "batch_results.json").read_text(encoding="utf-8"))[0]

    monkeypatch.setattr(batch_runner, "convert_and_grade_sandbox", grade_first)
    # Bridge cleanup starts after the last trial is submitted.
    monkeypatch.setattr(
        batch_runner, "kill_mcp_bridges", lambda *args: queued.set() if args else None
    )
    first, second = run()["trials"]
    assert first["passed"] and not first["error"]
    if change == "comment":
        assert second["passed"] and not second["error"]
        return
    assert second["error"] and not second["passed"]
    assert Path(second["session_archive_file"]).is_file()
    assert graded == ["T001"]

    if change == "oracle":
        oracle.write_bytes(b'{"canonical_answer":"one"}')
    manifest.write_text(original, encoding="utf-8")
    assert run(resume=True)["pass_at_1"] == 1.0
    assert calls == [("T001", 1), ("T001", 2), ("T001", 2)]
    assert graded == ["T001", "T001"]


@pytest.mark.parametrize("change", ["id", "prompt", "comment", "before_grade"])
def test_queued_task_cannot_replace_a_completed_grade(tmp_path, monkeypatch, change):
    from ce_runner import sandbox_helpers

    root = tmp_path / "tasks"
    _make_task_dir(root, "A001", "A001")
    manifest = _make_task_dir(root, "B002", "B002") / "task.yaml"
    original = manifest.read_text(encoding="utf-8")
    out = tmp_path / "traces"
    out.mkdir()
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(out))
    calls, chunks = [], []
    _patch_batch_env(
        monkeypatch, executed_calls=calls, setup_chunks=chunks, gateway_calls=[],
        score_by_call={("A001", 1): {"task_score": 0.25, "passed": False}},
    )

    def edit_between_chunks(*args, **kwargs):
        if len(chunks) == 1:
            manifest.write_text({
                "id": original.replace("task_id: B002", "task_id: A001"),
                "prompt": original + "prompt: changed\n",
                "comment": "# note\n" + original,
            }[change], encoding="utf-8")

    def edit_before_grade(_handle):
        if len(calls) == 2:
            manifest.write_text(original + "prompt: changed\n", encoding="utf-8")

    if change == "before_grade":
        monkeypatch.setattr(sandbox_helpers, "stop_sandbox_container", edit_before_grade)
    else:
        monkeypatch.setattr(batch_runner, "cleanup_parallel_workers", edit_between_chunks)

    def run(resume=None):
        batch_runner.run_batch(
            _make_batch_args(root, resume_from=resume),
            get_judge_config=lambda _: {"api_key": "k", "base_url": "u", "model": "m"},
            get_model_config=lambda _: {"api_key": "k", "base_url": "u", "model_id": "m"},
            get_user_agent_config=lambda _: {},
            discover_tasks=run_task.discover_tasks,
        )

    if change == "comment":
        run()
    else:
        with pytest.raises(SystemExit) as exc:
            run()
        assert exc.value.code == 1
        if change == "before_grade":
            assert calls == [("A001", 1), ("B002", 1)]
        else:
            assert chunks == [["A001"]]
            assert calls == [("A001", 1)]
        manifest.write_text(original, encoding="utf-8")
        run(str(out))
    assert calls == [("A001", 1)] + [("B002", 1)] * (2 if change == "before_grade" else 1)
    checkpoint = json.loads((out / batch_resume.CHECKPOINT_FILENAME).read_text(encoding="utf-8"))
    assert [(row["task_id"], row["trial"]["task_score"]) for row in checkpoint["entries"]] == [
        ("A001", 0.25), ("B002", 0.9),
    ]


def test_load_resume_state_rejects_invalid_trials_argument(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Invalid --trials"):
        batch_resume.load_resume_state(tmp_path, ["T001"], trials=0)
    with pytest.raises(ValueError, match="Invalid --trials"):
        batch_resume.load_resume_state(tmp_path, ["T001"], trials=True)  # type: ignore[arg-type]


@pytest.mark.parametrize("warned", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_resume_preserves_search_warning_when_no_trial_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, warned: bool, legacy: bool
) -> None:
    tasks = tmp_path / "tasks"
    task = _make_task_dir(tasks, "T001", "T001")
    with (task / "task.yaml").open("a", encoding="utf-8") as stream:
        stream.write("services:\n  - name: web_real\n")
    trace = tmp_path / "run"
    batch_resume.write_batch_checkpoint(
        trace,
        [_trial_entry("T001", 1)],
        task_meta={"T001": {}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
        web_real_warned_tasks={"T001"} if warned else set(),
    )
    if legacy:
        (trace / batch_resume.CHECKPOINT_FILENAME).unlink()
    results = trace / "batch_results.json"
    before = json.loads(results.read_bytes())[0]["task_note"]
    assert bool(before) == warned

    executed: list[tuple[str, int]] = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=executed,
        setup_chunks=[],
        gateway_calls=[],
        score_by_call={},
    )
    monkeypatch.setenv("SERP_DEV_KEY", "configured" if warned else "")
    batch_runner.run_batch(
        _make_batch_args(tasks, resume_from=str(trace)),
        get_judge_config=lambda _: {"model": "m", "base_url": "u"},
        get_model_config=lambda _: {"model_id": "m", "base_url": "u"},
        get_user_agent_config=lambda _: {},
        discover_tasks=run_task.discover_tasks,
    )
    assert executed == []
    assert json.loads(results.read_bytes())[0]["task_note"] == before


@pytest.mark.parametrize("flag", [1, 0, "false", None, []])
def test_invalid_search_warning_does_not_replace_checkpoint(tmp_path: Path, flag) -> None:
    options = {"task_meta": {"T001": {}}, "trials_per_task": 1, "chunk_size": 1, "n_chunks": 1}
    entry = _trial_entry("T001", 1)
    batch_resume.write_batch_checkpoint(tmp_path, [entry], web_real_warned_tasks={"T001"}, **options)
    checkpoint = tmp_path / "batch_checkpoint.json"
    results = tmp_path / "batch_results.json"
    before = checkpoint.read_bytes(), results.read_bytes()

    with pytest.raises(ValueError, match="web_real_warned"):
        batch_resume.write_batch_checkpoint(tmp_path, [dict(entry, web_real_warned=flag)], **options)
    assert (checkpoint.read_bytes(), results.read_bytes()) == before

    damaged = json.loads(before[0])
    damaged["entries"][0]["web_real_warned"] = flag
    checkpoint.write_text(json.dumps(damaged), encoding="utf-8")
    with pytest.raises(ValueError, match="web_real_warned"):
        batch_resume.load_resume_state(tmp_path, ["T001"], 1)


def test_retry_drops_search_warning_only_with_its_trial(tmp_path: Path) -> None:
    options = {
        "task_meta": {"T001": {}},
        "trials_per_task": 2,
        "chunk_size": 1,
        "n_chunks": 1,
    }
    clean = _trial_entry("T001", 1)
    failed = _trial_entry("T001", 2, passed=False, error="timeout")
    batch_resume.write_batch_checkpoint(tmp_path, [clean], **options)
    retained, _ = batch_resume.load_resume_state(tmp_path, ["T001"], 2)
    batch_resume.write_batch_checkpoint(
        tmp_path, [*retained, failed], web_real_warned_tasks={"T001"}, **options
    )
    results = tmp_path / "batch_results.json"
    assert json.loads(results.read_bytes())[0]["task_note"]
    retained, _ = batch_resume.load_resume_state(tmp_path, ["T001"], 2)
    batch_resume.write_batch_checkpoint(tmp_path, retained, **options)
    assert json.loads(results.read_bytes())[0]["task_note"]
    retained, pending = batch_resume.load_resume_state(
        tmp_path, ["T001"], 2, retry_failed=True
    )
    assert pending == {"T001": [2]}
    batch_resume.write_batch_checkpoint(tmp_path, retained, **options)
    assert json.loads(results.read_bytes())[0]["task_note"] == []


@pytest.mark.parametrize("companion", ["matching", "stale", "broken"])
def test_old_checkpoint_only_inherits_matching_search_notes(
    tmp_path: Path, companion: str
) -> None:
    options = {
        "task_meta": {"T001": {}},
        "trials_per_task": 1,
        "chunk_size": 1,
        "n_chunks": 1,
    }
    batch_resume.write_batch_checkpoint(
        tmp_path, [_trial_entry("T001", 1)], web_real_warned_tasks={"T001"}, **options
    )
    checkpoint = tmp_path / batch_resume.CHECKPOINT_FILENAME
    old = json.loads(checkpoint.read_bytes())
    old["entries"][0].pop("web_real_warned", None)
    checkpoint.write_text(json.dumps(old), encoding="utf-8")
    results = tmp_path / "batch_results.json"
    if companion == "stale":
        data = json.loads(results.read_bytes())
        data[0]["trials"][0]["session_id"] = "unrelated"
        results.write_text(json.dumps(data), encoding="utf-8")
    elif companion == "broken":
        results.write_bytes(b"{")
    retained, pending = batch_resume.load_resume_state(tmp_path, ["T001"], 1)
    assert pending == {"T001": []}
    batch_resume.write_batch_checkpoint(tmp_path, retained, **options)
    notes = json.loads(results.read_bytes())[0]["task_note"]
    assert bool(notes) == (companion == "matching")


def test_checkpoint_keeps_other_final_notes(tmp_path: Path) -> None:
    task = {"task_id": "T001", "task_note": ["review required"]}
    batch_resume.write_batch_checkpoint(
        tmp_path,
        [_trial_entry("T001", 1)],
        task_meta={"T001": {}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
        web_real_warned_tasks={"T001"},
        final_results=[task],
    )
    results = json.loads((tmp_path / "batch_results.json").read_bytes())
    assert results[0]["task_note"] == [
        "review required",
        "SERP_DEV_KEY not set — web_search returns empty results",
    ]
    assert task["task_note"] == ["review required"]


@pytest.mark.parametrize("retry", [False, True])
def test_resume_keeps_tool_parameter_order(tmp_path, retry):
    task = _make_task_dir(tmp_path / "tasks", "T001", "T001")
    manifest = task / "task.yaml"
    original = manifest.read_text(encoding="utf-8")

    def select(fields):
        manifest.write_text(
            original + "tools:\n  - name: read\n    input_schema:\n"
            "      properties: {" + fields + "}\n",
            encoding="utf-8",
        )
        return batch_runner._collect_task_inputs([str(task)])[2]

    out = tmp_path / "batch"
    out.mkdir()
    options = {"trials_per_task": 1, "chunk_size": 1, "n_chunks": 1}
    meta = select("user: {type: string, title: Who}, date: {type: string}")
    entry = _trial_entry("T001", 1, passed=not retry, score=0.5 if retry else 1.0)
    batch_resume.write_batch_checkpoint(out, [entry], task_meta=meta, **options)
    same = select("user: {title: Who, type: string}, date: {type: string}")
    retained, _ = batch_resume.load_resume_state(out, ["T001"], 1, task_meta=same)
    batch_resume.write_batch_checkpoint(out, retained, task_meta=same, **options)
    changed = select("date: {type: string}, user: {type: string, title: Who}")
    with pytest.raises(ValueError, match="order mismatch"):
        batch_resume.load_resume_state(
            out, ["T001"], 1, task_meta=changed, retry_failed=retry
        )

    # Resaving an old grade cannot establish the order under which it ran.
    checkpoint = out / "batch_checkpoint.json"
    saved = json.loads(checkpoint.read_bytes())
    del saved["entries"][0]["tool_order_sha256"]
    checkpoint.write_text(json.dumps(saved), encoding="utf-8")
    legacy, _ = batch_resume.load_resume_state(out, ["T001"], 1, task_meta=changed)
    batch_resume.write_batch_checkpoint(out, legacy, task_meta=changed, **options)
    assert "tool_order_sha256" not in json.loads(checkpoint.read_bytes())["entries"][0]


@pytest.mark.parametrize("change", ["prompt", "rename"])
@pytest.mark.parametrize("retry_failed", [False, True])
def test_resume_does_not_relabel_completed_work(tmp_path, monkeypatch, change, retry_failed):
    original = _make_task_dir(tmp_path / "original", "T001", "T001")
    manifest = original / "task.yaml"
    original_text = manifest.read_text(encoding="utf-8") + "prompt: {text: Read invoice}\n"
    manifest.write_text(original_text, encoding="utf-8")
    _, _, meta = batch_runner._collect_task_inputs([str(original)])
    out = tmp_path / "run"
    out.mkdir()
    batch_resume.write_batch_checkpoint(
        out, [_trial_entry("T001", 1)], task_meta=meta,
        trials_per_task=1, chunk_size=1, n_chunks=1,
    )
    saved = {p.name: p.read_bytes() for p in out.glob("*.json")}
    other = _make_task_dir(tmp_path / "other", "T001", "T001")
    replacement = other / "task.yaml"
    changed = (original_text.replace("Read invoice", "Pay invoice") if change == "prompt"
               else original_text.replace("Name T001", "Other task"))
    replacement.write_text(changed, encoding="utf-8")
    executed, setup, gateway = [], [], []
    _patch_batch_env(
        monkeypatch, executed_calls=executed, setup_chunks=setup,
        gateway_calls=gateway, score_by_call={},
    )
    args = _make_batch_args(other.parent, trials=1, resume_from=str(out), retry_failed=retry_failed)

    def resume():
        batch_runner.run_batch(
            args,
            get_judge_config=lambda _: {"api_key": "k", "base_url": "u", "model": "m"},
            get_model_config=lambda _: {"api_key": "k", "base_url": "u", "model_id": "m"},
            get_user_agent_config=lambda _: {},
            discover_tasks=run_task.discover_tasks,
        )

    with pytest.raises(SystemExit) as exc:
        resume()
    assert exc.value.code == 1
    assert {p.name: p.read_bytes() for p in out.glob("*.json")} == saved

    # Restoring the same definition in another directory releases the block.
    replacement.write_text("# moved\n" + original_text.replace(
        "prompt: {text: Read invoice}", "prompt:\n  text: Read invoice"
    ), encoding="utf-8")
    resume()
    assert not executed and not setup and not gateway
    assert json.loads((out / "batch_summary.json").read_text())["avg_score"] == 0.85


@pytest.mark.parametrize("by_id", [False, True])
def test_resume_matches_the_selected_grader(tmp_path: Path, by_id: bool) -> None:
    task = _make_task_dir(tmp_path / "tasks", "alias", "T001")
    local = task / "grader.py"
    local.write_text("credit = 0.5\n", encoding="utf-8")
    selected = local
    if by_id:
        selected = task.parent / "T001" / "grader.py"
        selected.parent.mkdir()
        selected.write_text("credit = 1.0\n", encoding="utf-8")

    def metadata() -> dict[str, dict[str, object]]:
        return batch_runner._collect_task_inputs([str(task)])[2]

    original = selected.read_bytes()
    error = _trial_entry("T001", 2, score=0.0, passed=False, error="timeout")
    checkpoint = Path(
        batch_resume.write_batch_checkpoint(
            tmp_path,
            [_trial_entry("T001", 1), error],
            task_meta=metadata(),
            trials_per_task=2,
            chunk_size=1,
            n_chunks=1,
        )
    )
    saved = checkpoint.read_bytes()

    def pending() -> list[int]:
        return batch_resume.load_resume_state(
            tmp_path, ["T001"], 2, task_meta=metadata(), retry_failed=True
        )[1]["T001"]

    if by_id:
        local.write_text("credit = 0.25\n", encoding="utf-8")
    assert pending() == [2]
    selected.write_text("credit = 0.0\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"T001.*grader\.py"):
        pending()
    selected.unlink()
    with pytest.raises(ValueError, match=r"T001.*grader\.py"):
        pending()
    assert checkpoint.read_bytes() == saved

    selected.write_bytes(original)
    assert pending() == [2]
    legacy = json.loads(saved)
    legacy.pop("task_grader_sha256")
    checkpoint.write_text(json.dumps(legacy), encoding="utf-8")
    selected.write_text("credit = 0.75\n", encoding="utf-8")
    assert pending() == [2]


@pytest.mark.parametrize("nested", [False, True], ids=["direct", "nested"])
def test_resume_tracks_inherited_peer_grader(tmp_path: Path, nested: bool) -> None:
    tasks = tmp_path / "tasks"
    task = _make_task_dir(tasks, "T044", "T044")
    peer = tasks / "T043zh"
    peer.mkdir()
    if nested:
        (peer / "grader.py").write_text(
            "from claw_eval.graders.base import load_peer_grader\n"
            "Base = load_peer_grader(task_id='T042')\n",
            encoding="utf-8",
        )
        peer = tasks / "T042"
        peer.mkdir()
    (peer / "grader.py").write_text("denominator = 8\n", encoding="utf-8")
    (task / "grader.py").write_text(
        "from claw_eval.graders.base import load_peer_grader\n"
        "_Base = load_peer_grader(\"T043zh\")\n",
        encoding="utf-8",
    )

    def metadata() -> dict[str, dict[str, object]]:
        return batch_runner._collect_task_inputs([str(task)])[2]

    original = metadata()
    error = _trial_entry("T044", 2, score=0.0, passed=False, error="timeout")
    checkpoint = Path(
        batch_resume.write_batch_checkpoint(
            tmp_path,
            [_trial_entry("T044", 1), error],
            task_meta=original,
            trials_per_task=2,
            chunk_size=1,
            n_chunks=1,
        )
    )
    saved = checkpoint.read_bytes()

    unrelated = tasks / "T999"
    unrelated.mkdir()
    (unrelated / "grader.py").write_text("credit = 1.0\n", encoding="utf-8")
    assert metadata()["T044"]["task_grader_sha256"] == original["T044"]["task_grader_sha256"]

    (peer / "grader.py").write_text("denominator = 12\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"T044.*grader\.py"):
        batch_resume.load_resume_state(
            tmp_path, ["T044"], 2, task_meta=metadata(), retry_failed=True
        )
    assert checkpoint.read_bytes() == saved

    retry = tmp_path / "retry"
    retry.mkdir()
    batch_resume.write_batch_checkpoint(
        retry,
        [error],
        task_meta=original,
        trials_per_task=2,
        chunk_size=1,
        n_chunks=1,
    )
    assert batch_resume.load_resume_state(
        retry, ["T044"], 2, task_meta=metadata(), retry_failed=True
    ) == ([], {"T044": [1, 2]})


def test_changed_definition_can_replace_discarded_errors_only(tmp_path):
    task = _make_task_dir(tmp_path / "tasks", "T001", "T001")
    _, _, original = batch_runner._collect_task_inputs([str(task)])
    error = _trial_entry("T001", 1, score=0.0, passed=False, error="timeout")
    batch_resume.write_batch_checkpoint(
        tmp_path, [error], task_meta=original, trials_per_task=2, chunk_size=1, n_chunks=1
    )
    with (task / "task.yaml").open("a", encoding="utf-8") as stream:
        stream.write("version: 2\n")
    _, _, changed = batch_runner._collect_task_inputs([str(task)])
    with pytest.raises(ValueError, match="definition mismatch for T001"):
        batch_resume.load_resume_state(tmp_path, ["T001"], 2, task_meta=changed)
    assert batch_resume.load_resume_state(
        tmp_path, ["T001"], 2, task_meta=changed, retry_failed=True
    ) == ([], {"T001": [1, 2]})

    # Retaining even one completed trial would mix definitions.
    batch_resume.write_batch_checkpoint(
        tmp_path, [error, _trial_entry("T001", 2)], task_meta=original,
        trials_per_task=2, chunk_size=1, n_chunks=1,
    )
    with pytest.raises(ValueError, match="definition mismatch for T001"):
        batch_resume.load_resume_state(
            tmp_path, ["T001"], 2, task_meta=changed, retry_failed=True
        )


# ---------------------------------------------------------------------------
# 4. Legacy resume tolerates damaged companion summaries
# ---------------------------------------------------------------------------


def test_legacy_resume_ignores_damaged_summary(tmp_path: Path) -> None:
    damages = {
        "truncated": b'{"tasks": 1, "trials_per_task":',
        "empty": b"",
        "duplicate": b'{"trials_per_task": 1, "trials_per_task": 2}',
        "invalid-utf8": b"\xff\xfe\x00",
    }
    for name, damage in damages.items():
        root = tmp_path / name
        root.mkdir()
        results = [
            {"task_id": "T001", "trials": [_trial_entry("T001", 1, score=0.9)["trial"]]},
            {"task_id": "T002", "trials": [_trial_entry("T002", 1, score=0.8)["trial"]]},
        ]
        results_path = root / "batch_results.json"
        results_path.write_text(json.dumps(results), encoding="utf-8")
        summary_path = root / "batch_summary.json"
        summary_path.write_bytes(damage)
        before = (results_path.read_bytes(), summary_path.read_bytes())

        retained, pending = batch_resume.load_resume_state(
            root, ["T001", "T002", "T003"], trials=2
        )
        assert [(e["task_id"], e["trial"]["trial"]) for e in retained] == [
            ("T001", 1),
            ("T002", 1),
        ], name
        assert pending == {"T001": [2], "T002": [2], "T003": [1, 2]}, name
        assert (results_path.read_bytes(), summary_path.read_bytes()) == before, name


def test_legacy_retry_failed_with_damaged_summary_reschedules_errors(
    tmp_path: Path,
) -> None:
    results = [
        {
            "task_id": "T001",
            "trials": [
                _trial_entry("T001", 1, score=0.9, passed=True)["trial"],
                _trial_entry("T001", 2, score=0.0, passed=False, error="timeout")["trial"],
            ],
        }
    ]
    (tmp_path / "batch_results.json").write_text(json.dumps(results), encoding="utf-8")
    (tmp_path / "batch_summary.json").write_text("{", encoding="utf-8")

    retained, pending = batch_resume.load_resume_state(
        tmp_path, ["T001"], trials=2, retry_failed=True
    )
    assert [(e["task_id"], e["trial"]["trial"]) for e in retained] == [("T001", 1)]
    assert pending == {"T001": [2]}


def test_legacy_damaged_summary_still_validates_results(tmp_path: Path) -> None:
    cases = [
        ("missing-results", None, ["T001"], 1, "No batch_checkpoint.json or batch_results.json"),
        ("corrupt-results", "{broken", ["T001"], 1, r"Failed to read .*batch_results\.json"),
        ("non-list-results", {}, ["T001"], 1, "expected JSON array of task results"),
        (
            "non-list-trials",
            [{"task_id": "T001", "trials": {}}],
            ["T001"],
            1,
            "expected 'trials' list",
        ),
        (
            "invalid-outcome",
            [{"task_id": "T001", "trials": [{"trial": 1, "passed": "false"}]}],
            ["T001"],
            1,
            "boolean 'passed'",
        ),
        (
            "invalid-error",
            [{"task_id": "T001", "trials": [{"trial": 1, "error": []}]}],
            ["T001"],
            1,
            "'error' for task 'T001'",
        ),
        (
            "null-task-score",
            [{"task_id": "T001", "trials": [{"trial": 1, "task_score": None}]}],
            ["T001"],
            1,
            "numeric 'task_score'",
        ),
        (
            "trial-out-of-range",
            [{"task_id": "T001", "trials": [{"trial": 2, "passed": True, "task_score": 1.0}]}],
            ["T001"],
            1,
            "invalid trial number",
        ),
        (
            "omitted-task",
            [
                {"task_id": "T001", "trials": [_trial_entry("T001", 1)["trial"]]},
                {"task_id": "T002", "trials": [_trial_entry("T002", 1)["trial"]]},
            ],
            ["T001"],
            1,
            "omits previously recorded task",
        ),
        (
            "omitted-empty-task",
            [
                {"task_id": "T001", "trials": [_trial_entry("T001", 1)["trial"]]},
                {"task_id": "T002", "trials": [], "error": "worker unavailable"},
            ],
            ["T001"],
            1,
            "omits previously recorded task",
        ),
    ]
    for name, payload, selection, trials, match in cases:
        root = tmp_path / name
        root.mkdir()
        if payload is not None:
            results_path = root / "batch_results.json"
            if isinstance(payload, str):
                results_path.write_text(payload, encoding="utf-8")
            else:
                results_path.write_text(json.dumps(payload), encoding="utf-8")
        (root / "batch_summary.json").write_text('{"trials_per_task":', encoding="utf-8")
        with pytest.raises(ValueError, match=match):
            batch_resume.load_resume_state(root, selection, trials=trials)


def test_legacy_damaged_summary_keeps_search_warning(tmp_path: Path) -> None:
    results = [
        {
            "task_id": "T001",
            "trials": [_trial_entry("T001", 1)["trial"]],
            "task_note": [batch_resume.SEARCH_WARNING],
        },
        {
            "task_id": "T002",
            "trials": [_trial_entry("T002", 1)["trial"]],
            "task_note": [],
        },
    ]
    (tmp_path / "batch_results.json").write_text(json.dumps(results), encoding="utf-8")
    (tmp_path / "batch_summary.json").write_text("{", encoding="utf-8")

    retained, _ = batch_resume.load_resume_state(tmp_path, ["T001", "T002"], trials=1)
    flags = {entry["task_id"]: entry["web_real_warned"] for entry in retained}
    assert flags == {"T001": True, "T002": False}


def test_legacy_valid_summary_still_checks_trial_count(tmp_path: Path) -> None:
    results = [{"task_id": "T001", "trials": [_trial_entry("T001", 1)["trial"]]}]
    (tmp_path / "batch_results.json").write_text(json.dumps(results), encoding="utf-8")
    summary = tmp_path / "batch_summary.json"
    summary.write_text(json.dumps({"trials_per_task": 2}), encoding="utf-8")

    with pytest.raises(ValueError, match="Resume trial count mismatch"):
        batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)

    summary.write_text(json.dumps({"trials_per_task": 1}), encoding="utf-8")
    retained, pending = batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)
    assert [(e["task_id"], e["trial"]["trial"]) for e in retained] == [("T001", 1)]
    assert pending == {"T001": []}


def test_legacy_resume_tolerates_summary_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = [{"task_id": "T001", "trials": [_trial_entry("T001", 1)["trial"]]}]
    (tmp_path / "batch_results.json").write_text(json.dumps(results), encoding="utf-8")
    summary = tmp_path / "batch_summary.json"
    summary.write_text(json.dumps({"trials_per_task": 5}), encoding="utf-8")

    original_is_file = Path.is_file

    def guarded_is_file(self: Path) -> bool:
        if self == summary:
            raise PermissionError(13, "Permission denied", str(self))
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", guarded_is_file)

    retained, pending = batch_resume.load_resume_state(tmp_path, ["T001", "T002"], trials=2)
    assert [(e["task_id"], e["trial"]["trial"]) for e in retained] == [("T001", 1)]
    assert pending == {"T001": [2], "T002": [1, 2]}


def test_legacy_resume_tolerates_summary_recursion_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = [{"task_id": "T001", "trials": [_trial_entry("T001", 1)["trial"]]}]
    (tmp_path / "batch_results.json").write_text(json.dumps(results), encoding="utf-8")
    summary = tmp_path / "batch_summary.json"
    summary.write_text(json.dumps({"trials_per_task": 5}), encoding="utf-8")

    original_load = batch_resume.json.load

    def guarded_load(handle: Any, *args: Any, **kwargs: Any) -> Any:
        if getattr(handle, "name", "") == str(summary):
            raise RecursionError("maximum recursion depth exceeded while decoding JSON")
        return original_load(handle, *args, **kwargs)

    monkeypatch.setattr(batch_resume.json, "load", guarded_load)

    retained, pending = batch_resume.load_resume_state(tmp_path, ["T001", "T002"], trials=2)
    assert [(e["task_id"], e["trial"]["trial"]) for e in retained] == [("T001", 1)]
    assert pending == {"T001": [2], "T002": [1, 2]}


def test_checkpoint_resume_ignores_damaged_summary(tmp_path: Path) -> None:
    batch_resume.write_batch_checkpoint(
        tmp_path,
        [_trial_entry("T001", 1, score=0.9, passed=True)],
        task_meta={"T001": {}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
    )
    (tmp_path / "batch_summary.json").write_text("{", encoding="utf-8")

    retained, pending = batch_resume.load_resume_state(tmp_path, ["T001"], trials=1)
    assert [(e["task_id"], e["trial"]["trial"]) for e in retained] == [("T001", 1)]
    assert pending == {"T001": []}


def test_legacy_damaged_companions_keep_evidence_safe(tmp_path: Path) -> None:
    cases = [
        ("summary-only", b"{", False, True),
        ("both", b"{", True, False),
    ]
    for name, summary_damage, damage_map, relocated in cases:
        original = tmp_path / name / "original"
        resumed = tmp_path / name / "resumed"
        (original / "sessions").mkdir(parents=True)
        trace = original / "t1.jsonl"
        archive = original / "sessions" / "t1.session.jsonl"
        trace.write_text("local grade", encoding="utf-8")
        archive.write_text("local session", encoding="utf-8")
        entry = _trial_entry(
            "T001", 1, trace_file=str(trace), session_archive_file=str(archive)
        )
        (original / "batch_results.json").write_text(
            json.dumps([{"task_id": "T001", "trials": [entry["trial"]]}]),
            encoding="utf-8",
        )
        (original / "batch_summary.json").write_bytes(summary_damage)
        map_path = original / "session_map.json"
        if damage_map:
            map_path.write_text("{", encoding="utf-8")
        else:
            map_path.write_text(
                json.dumps({"trace_dir": str(original), "entries": []}),
                encoding="utf-8",
            )
        original.rename(resumed)

        retained, pending = batch_resume.load_resume_state(resumed, ["T001"], trials=1)
        assert pending == {"T001": []}, name
        trial = retained[0]["trial"]
        expected_trace = str(resumed / "t1.jsonl") if relocated else str(trace)
        expected_archive = (
            str(resumed / "sessions" / "t1.session.jsonl") if relocated else str(archive)
        )
        assert trial["trace_file"] == expected_trace, name
        assert trial["session_archive_file"] == expected_archive, name


def test_legacy_damaged_summary_keeps_empty_trial_task(tmp_path: Path) -> None:
    results = [
        {"task_id": "T001", "trials": [_trial_entry("T001", 1)["trial"]]},
        {"task_id": "T002", "trials": [], "error": "worker unavailable"},
    ]
    (tmp_path / "batch_results.json").write_text(json.dumps(results), encoding="utf-8")
    (tmp_path / "batch_summary.json").write_text("{", encoding="utf-8")

    retained, pending = batch_resume.load_resume_state(
        tmp_path, ["T001", "T002"], trials=1
    )
    assert [(e["task_id"], e["trial"]["trial"]) for e in retained] == [("T001", 1)]
    assert pending == {"T001": [], "T002": [1]}


def test_legacy_damaged_summary_keeps_latest_duplicate_trial(tmp_path: Path) -> None:
    results = [
        {
            "task_id": "T001",
            "trials": [
                _trial_entry("T001", 1, score=0.0, passed=False, error="first failed")["trial"],
                _trial_entry("T001", 1, score=0.92, passed=True)["trial"],
            ],
        }
    ]
    (tmp_path / "batch_results.json").write_text(json.dumps(results), encoding="utf-8")
    (tmp_path / "batch_summary.json").write_text("{", encoding="utf-8")

    retained, pending = batch_resume.load_resume_state(
        tmp_path, ["T001"], trials=1, retry_failed=True
    )
    assert len(retained) == 1
    assert retained[0]["trial"]["task_score"] == 0.92
    assert pending == {"T001": []}


def test_resume_keeps_an_escaped_session_path_without_repeating_work(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    for tid in ("T001", "T002"):
        _make_task_dir(tasks, tid, tid)
    run = tmp_path / "run"
    run.mkdir()
    # POSIX filenames can contain bytes that Python represents with surrogateescape.
    origin = "worker/\udcff.session.jsonl"
    trial = _trial_entry("T001", 1, trace_file=str(run / "first.jsonl"))["trial"]
    trial["session_origin_file"] = origin
    results = run / "batch_results.json"
    results.write_text(json.dumps([{"task_id": "T001", "trials": [trial]}]), encoding="utf-8")
    calls = []
    _patch_batch_env(
        monkeypatch, executed_calls=calls, setup_chunks=[], gateway_calls=[], score_by_call={}
    )
    monkeypatch.setattr("ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "worker"))

    for _ in range(2):
        batch_runner.run_batch(
            _make_batch_args(tasks, resume_from=str(run)),
            lambda _: {"model": "judge", "base_url": "mock"},
            lambda _: {"model_id": "agent", "base_url": "mock"},
            lambda _: {},
            run_task.discover_tasks,
        )
        assert calls == [("T002", 1)]
        saved, pending = batch_resume.load_resume_state(run, ["T001", "T002"], 1)
        assert pending == {"T001": [], "T002": []}
        assert saved[0]["trial"] == trial
        assert json.loads(results.read_text(encoding="utf-8"))[0]["trials"] == [trial]
        mapping = json.loads((run / "session_map.json").read_text(encoding="utf-8"))
        assert mapping["entries"][0]["original_session_path"] == origin


def test_run_batch_resumes_legacy_batch_with_damaged_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tasks_root = tmp_path / "tasks"
    _make_task_dir(tasks_root, "T001", "T001")
    _make_task_dir(tasks_root, "T002", "T002")
    resume_dir = tmp_path / "trace_legacy"
    resume_dir.mkdir()
    done = _trial_entry("T001", 1, score=0.8, passed=True)
    (resume_dir / "batch_results.json").write_text(
        json.dumps([{"task_id": "T001", "trials": [done["trial"]]}]),
        encoding="utf-8",
    )
    (resume_dir / "batch_summary.json").write_text(
        '{"tasks": 2, "trials_per_task":', encoding="utf-8"
    )
    executed: list[tuple[str, int]] = []
    setup_chunks: list[list[str]] = []
    gateway_calls: list[str] = []
    _patch_batch_env(
        monkeypatch,
        executed_calls=executed,
        setup_chunks=setup_chunks,
        gateway_calls=gateway_calls,
        score_by_call={("T002", 1): {"task_score": 1.0, "passed": True}},
    )
    args = _make_batch_args(tasks_root, trials=1, resume_from=str(resume_dir))
    batch_runner.run_batch(
        args,
        get_judge_config=lambda _c: {"api_key": "k", "base_url": "u", "model": "m"},
        get_model_config=lambda _c: {"api_key": "k", "base_url": "u", "model_id": "m"},
        get_user_agent_config=lambda _c: {},
        discover_tasks=run_task.discover_tasks,
    )
    assert executed == [("T002", 1)]
    assert setup_chunks == [["T002"]]
    results = json.loads((resume_dir / "batch_results.json").read_text(encoding="utf-8"))
    assert {row["task_id"] for row in results} == {"T001", "T002"}
    summary = json.loads((resume_dir / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary["tasks"] == 2
    assert summary["avg_score"] == 0.9
    assert summary["errored"] == 0


def test_completed_grade_wakes_chunk_checkpoint_without_polling(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    _make_task_dir(tasks, "T001", "T001")
    out = tmp_path / "traces"
    out.mkdir()
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(out))
    calls = []
    real_sleep = time.sleep
    _patch_batch_env(
        monkeypatch,
        executed_calls=calls,
        setup_chunks=[],
        gateway_calls=[],
        score_by_call={},
    )
    monkeypatch.setattr(batch_runner.time, "sleep", lambda seconds: real_sleep(seconds) if seconds == 0.5 else None)
    grade = batch_runner.convert_and_grade_sandbox
    started = threading.Event()
    submitted = threading.Event()
    release = threading.Event()
    checkpoints = []
    original_write = batch_runner.write_batch_checkpoint

    def blocked_grade(*args, **kwargs):
        started.set()
        assert release.wait(timeout=10)
        return grade(*args, **kwargs)

    def wrapped_write(*args, **kwargs):
        checkpoints.append(time.monotonic())
        return original_write(*args, **kwargs)

    monkeypatch.setattr(batch_runner, "convert_and_grade_sandbox", blocked_grade)
    monkeypatch.setattr(batch_runner, "write_batch_checkpoint", wrapped_write)
    monkeypatch.setattr(batch_runner, "kill_mcp_bridges", lambda *args: submitted.set() if args else None)

    def run():
        batch_runner.run_batch(
            _make_batch_args(tasks, trials=1),
            lambda _: {"api_key": "k", "base_url": "u", "model": "m"},
            lambda _: {"api_key": "k", "base_url": "u", "model_id": "m"},
            lambda _: {},
            run_task.discover_tasks,
        )

    thread = threading.Thread(target=run)
    thread.start()
    assert started.wait(timeout=10)
    assert submitted.wait(timeout=10)
    time.sleep(0.05)
    release.set()
    completed = time.monotonic()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert checkpoints
    assert checkpoints[0] - completed < 0.2
