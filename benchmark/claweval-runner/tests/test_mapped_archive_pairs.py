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

"""Match batch evidence after the worker keeps its first session copy."""

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

from ce_runner import batch_resume, batch_runner, run_task, sandbox

from .test_batch_resume import _make_batch_args, _make_task_dir, _patch_batch_env

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "compare_session_trace_tokens.py"
)


def _session(path, tokens=11):
    path.parent.mkdir(parents=True, exist_ok=True)
    event = {
        "type": "message",
        "message": {"role": "assistant", "usage": {"input": tokens, "output": 2}},
    }
    path.write_text(json.dumps(event) + "\n", encoding="utf-8")


def _trace(path, tokens=11):
    rows = [
        {"type": "trace_start", "task_id": "T001"},
        {
            "type": "message",
            "message": {"role": "assistant"},
            "usage": {"input_tokens": tokens, "output_tokens": 2},
        },
        {"type": "trace_end", "model_input_tokens": tokens, "model_output_tokens": 2},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _audit(run, dest):
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--root",
            str(run.parent),
            "--run",
            run.name,
            "--csv",
            str(dest),
        ],
        check=False,
        text=True,
        capture_output=True,
    )


def _rows(run):
    dest = run.parent / "audit.csv"
    proc = _audit(run, dest)
    assert proc.returncode == 0, proc.stderr
    with dest.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.mark.parametrize("retry_tokens,expected", [(11, "ok"), (25, "input")])
def test_worker_archive_survives_failed_second_copy(
    tmp_path, monkeypatch, retry_tokens, expected
):
    tasks = tmp_path / "tasks"
    _make_task_dir(tasks, "T001", "T001")
    run = tmp_path / "run"
    run.mkdir()
    _patch_batch_env(
        monkeypatch,
        executed_calls=[],
        setup_chunks=[],
        gateway_calls=[],
        score_by_call={},
    )
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(run))
    monkeypatch.setattr(
        "ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "worker")
    )

    def agent(*args, **kwargs):
        source = tmp_path / "worker/current.jsonl"
        _session(source)
        return str(source)

    def convert(source, task, trace, **kwargs):
        _trace(Path(trace), retry_tokens)
        return True

    monkeypatch.setattr(batch_runner, "run_agent", agent)
    monkeypatch.setattr(
        batch_runner, "convert_and_grade_sandbox", sandbox.convert_and_grade_sandbox
    )
    monkeypatch.setattr("ce_runner.pipeline.phase_convert", convert)
    monkeypatch.setattr(
        "ce_runner.pipeline.archive_session_alongside_trace", lambda *a: ""
    )
    monkeypatch.setattr(
        "ce_runner.pipeline.phase_grade",
        lambda *a, **kw: {"passed": True, "task_score": 1.0},
    )
    batch_runner.run_batch(
        _make_batch_args(tasks),
        lambda _: {"api_key": "k", "base_url": "u", "model": "m"},
        lambda _: {"api_key": "k", "base_url": "u", "model_id": "m"},
        lambda _: {},
        run_task.discover_tasks,
    )
    (entry,) = json.loads((run / "session_map.json").read_text())["entries"]
    assert (run / entry["session_file"]).is_file() and (
        run / entry["trace_file"]
    ).is_file()
    assert "_t1_" in entry["session_file"]
    moved = run.rename(tmp_path / "moved")
    (row,) = _rows(moved)
    assert row["status"] == expected
    assert row["trial"] == Path(entry["trace_file"]).stem
    assert row["session_input"] == "11" and row["trace_input"] == str(retry_tokens)


def _mapped(tmp_path):
    run = tmp_path / "run"
    session = run / "sessions/T001_t1_saved.session.jsonl"
    trace = run / "T001_converted.jsonl"
    _session(session)
    _trace(trace)
    row = {
        "trial": 1,
        "trace_file": str(trace),
        "session_archive_file": str(session),
        "session_id": "s",
    }
    batch_resume.write_batch_checkpoint(
        run,
        [{"task_id": "T001", "trial": row}],
        task_meta={"T001": {}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=1,
        final_results=[],
    )
    return run


@pytest.mark.parametrize("trial", [0, 1, 2])
def test_worker_mapping_needs_a_unique_positive_trial(tmp_path, trial):
    run = _mapped(tmp_path)
    mapping = run / "session_map.json"
    data = json.loads(mapping.read_bytes())
    session = f"sessions/T001_t{trial}_other.session.jsonl"
    trace = "T001_other.jsonl"
    _session(run / session, tokens=22)
    _trace(run / trace, tokens=22)
    data["entries"].append({
        "task_id": "T001", "trial": trial, "session_file": session, "trace_file": trace,
    })
    mapping.write_text(json.dumps(data), encoding="utf-8")

    rows = {row["trial"]: row["status"] for row in _rows(run)}
    if trial == 2:
        assert rows == {"T001_converted": "ok", "T001_other": "ok"}
        return
    assert rows["T001_other"] == "missing_session"
    assert rows[f"T001_t{trial}_other"] == "missing_trace"
    if trial == 1:
        assert rows["T001_converted"] == "missing_session"
        assert rows["T001_t1_saved"] == "missing_trace"
    else:
        assert rows["T001_converted"] == "ok"


@pytest.mark.parametrize(
    "field,short_name",
    [
        ("trace_file", "T001.jsonl"),
        ("trace_file", "T001_.jsonl"),
        ("session_file", "sessions/T001_t1_.session.jsonl"),
    ],
)
def test_mapped_pair_requires_both_filename_suffixes(tmp_path, field, short_name):
    run = _mapped(tmp_path)
    mapping = run / "session_map.json"
    data = json.loads(mapping.read_bytes())
    entry = data["entries"][0]
    (run / entry[field]).rename(run / short_name)
    entry[field] = short_name
    mapping.write_text(json.dumps(data), encoding="utf-8")

    rows = {row["status"]: row for row in _rows(run)}
    assert set(rows) == {"missing_session", "missing_trace"}
    assert rows["missing_session"]["trace_input"] == "11"
    assert rows["missing_trace"]["session_input"] == "11"


def test_same_stem_pair_needs_no_worker_suffix(tmp_path):
    run = tmp_path / "run"
    _session(run / "sessions/T001.session.jsonl")
    _trace(run / "T001.jsonl")
    (row,) = _rows(run)
    assert row["status"] == "ok"


@pytest.mark.parametrize("mapped", [False, True])
@pytest.mark.parametrize("shared", ["session", "trace"])
def test_audit_cannot_confirm_two_pairs_from_one_file(tmp_path, mapped, shared):
    run = _mapped(tmp_path)
    first = run / "sessions/T001_t1_saved.session.jsonl"
    trace = run / "T001_converted.jsonl"
    if not mapped:
        trace = trace.rename(run / "T001_t1_saved.jsonl")
    second = run / "sessions/T001_t2_other.session.jsonl"
    other = run / ("T001_other.jsonl" if mapped else "T001_t2_other.jsonl")
    if shared == "session":
        second.hardlink_to(first)
        _trace(other)
    else:
        _session(second)
        other.symlink_to(trace.name)
    if mapped:
        mapping = run / "session_map.json"
        data = json.loads(mapping.read_bytes())
        data["entries"].append({
            "task_id": "T001", "trial": 2, "session_file": f"sessions/{second.name}",
            "trace_file": other.name,
        })
        mapping.write_text(json.dumps(data), encoding="utf-8")
    _session(run / "sessions/independent.session.jsonl")
    _trace(run / "independent.jsonl")

    rows = {row["trial"]: row for row in _rows(run)}
    assert rows.pop("independent")["status"] == "ok"
    assert set(rows) == {trace.stem, other.stem}
    for row in rows.values():
        assert row["status"] == "insufficient_evidence"
        assert row["session_input"] == row["trace_input"] == "11"


def test_same_stem_pair_wins_over_a_stale_map(tmp_path):
    run = _mapped(tmp_path)
    _session(run / "sessions/T001_converted.session.jsonl", tokens=17)
    results = {row["trial"]: row for row in _rows(run)}
    assert results["T001_converted"]["session_input"] == "17"
    assert results["T001_converted"]["status"] == "input"
    assert results["T001_t1_saved"]["status"] == "missing_trace"


@pytest.mark.parametrize("declared", ["T002", None, 1])
def test_map_cannot_override_a_conflicting_trace_header(tmp_path, declared):
    run = _mapped(tmp_path)
    trace = run / "T001_converted.jsonl"
    lines = trace.read_text(encoding="utf-8").splitlines()
    lines[0] = json.dumps({"type": "trace_start", "task_id": declared})
    trace.write_text("\n".join(lines) + "\n", encoding="utf-8")

    rows = {row["trial"]: row for row in _rows(run)}
    assert rows["T001_converted"]["status"] == "missing_session"
    assert rows["T001_converted"]["trace_input"] == "11"
    assert rows["T001_t1_saved"]["status"] == "missing_trace"
    assert rows["T001_t1_saved"]["session_input"] == "11"


def test_map_still_pairs_legacy_trace_without_header_task_id(tmp_path):
    run = _mapped(tmp_path)
    trace = run / "T001_converted.jsonl"
    lines = trace.read_text(encoding="utf-8").splitlines()
    lines[0] = json.dumps({"type": "trace_start"})
    trace.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (row,) = _rows(run)
    assert row["status"] == "ok"


def test_mapped_pair_does_not_hide_unrelated_evidence(tmp_path):
    run = _mapped(tmp_path)
    _session(run / "sessions/T002_session.session.jsonl")
    _trace(run / "T003_trace.jsonl")
    _session(run / "sessions/T004_ok.session.jsonl")
    _trace(run / "T004_ok.jsonl")
    assert [(r["trial"], r["status"]) for r in _rows(run)] == [
        ("T001_converted", "ok"),
        ("T002_session", "missing_trace"),
        ("T003_trace", "missing_session"),
        ("T004_ok", "ok"),
    ]


@pytest.mark.parametrize(
    "damage", ["absent", "broken", "nonfinite", "ambiguous", "external", "missing", "task", "trial"]
)
def test_unverified_mapping_keeps_missing_diagnostics(tmp_path, damage):
    run = _mapped(tmp_path)
    mapping = run / "session_map.json"
    payload = json.loads(mapping.read_text())
    item = payload["entries"][0]
    if damage == "absent":
        mapping.unlink()
    elif damage == "broken":
        mapping.write_text("{")
    else:
        if damage == "nonfinite":
            item["elapsed"] = float("nan")
        elif damage == "ambiguous":
            other = "sessions/T001_t2_other.session.jsonl"
            _session(run / other)
            payload["entries"].append(dict(item, session_file=other))
        elif damage == "task":
            item["task_id"] = "T002"
        elif damage == "trial":
            item["trial"] = 2
        elif damage == "external":
            _session(tmp_path / "outside.session.jsonl")
            item["session_file"] = "../outside.session.jsonl"
        else:
            item["trace_file"] = "T001_missing.jsonl"
        mapping.write_text(json.dumps(payload))
    assert {row["status"] for row in _rows(run)} == {"missing_trace", "missing_session"}


@pytest.mark.parametrize(
    "target",
    [
        "session_map.json",
        "sessions/T001_t1_saved.session.jsonl",
        "T001_converted.jsonl",
    ],
)
def test_audit_csv_cannot_replace_pairing_evidence(tmp_path, target):
    run = _mapped(tmp_path)
    source = run / target
    before = source.read_bytes()
    assert _audit(run, source).returncode != 0
    assert source.read_bytes() == before
