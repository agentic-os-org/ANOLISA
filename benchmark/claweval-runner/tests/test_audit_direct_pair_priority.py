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

"""A mapped same-stem pair keeps priority over a worker retry for its trial."""

import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compare_session_trace_tokens.py"
SPEC = importlib.util.spec_from_file_location("audit_priority", SCRIPT)
AUDIT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(AUDIT)


def _session(path, tokens=11):
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"type": "message", "message": {"role": "assistant", "usage": {"input": tokens, "output": 2}}}
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")


def _trace(path, tokens=11, task="T001"):
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"type": "trace_start", "task_id": task},
        {"type": "message", "message": {"role": "assistant"}, "usage": {"input_tokens": tokens, "output_tokens": 2}},
        {"type": "trace_end", "model_input_tokens": tokens, "model_output_tokens": 2},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _run_dir(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    return run


def _pair(run, stem, tokens):
    _session(run / f"sessions/{stem}.session.jsonl", tokens)
    _trace(run / f"{stem}.jsonl", tokens)


def _map(run, entries):
    (run / "session_map.json").write_text(json.dumps({"entries": entries}), encoding="utf-8")


def _entry(stem, trace_stem, task="T001", trial=1):
    return {"task_id": task, "trial": trial, "session_file": f"sessions/{stem}.session.jsonl", "trace_file": f"{trace_stem}.jsonl"}


def _pairs(run):
    return {stem: (session is not None, trace is not None) for stem, session, trace in AUDIT.find_pairs(run)}

def test_direct_pair_wins_over_same_trial_worker(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_native", 22)
    _session(run / "sessions/T001_t1_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    _map(run, [_entry("T001_native", "T001_native"), _entry("T001_t1_saved", "T001_converted")])
    assert _pairs(run)["T001_native"] == (True, True)

def test_conflicting_worker_files_remain_unmatched(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_native", 22)
    _session(run / "sessions/T001_t1_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    _map(run, [_entry("T001_native", "T001_native"), _entry("T001_t1_saved", "T001_converted")])
    pairs = _pairs(run)
    assert pairs["T001_converted"] == (False, True)
    assert pairs["T001_t1_saved"] == (True, False)

def test_direct_pair_keeps_22_token_pair_after_conflict(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_native", 22)
    _session(run / "sessions/T001_t1_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    _map(run, [_entry("T001_native", "T001_native"), _entry("T001_t1_saved", "T001_converted")])
    pairs = _pairs(run)
    assert sorted(pairs) == ["T001_converted", "T001_native", "T001_t1_saved"]
    assert pairs["T001_native"] == (True, True)

def test_worker_joins_when_trial_differs(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_native", 22)
    _session(run / "sessions/T001_t2_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    _map(run, [_entry("T001_native", "T001_native", trial=1), _entry("T001_t2_saved", "T001_converted", trial=2)])
    assert _pairs(run)["T001_converted"] == (True, True)

def test_worker_joins_without_direct_mapping(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_native", 22)
    _session(run / "sessions/T001_t1_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    _map(run, [_entry("T001_t1_saved", "T001_converted")])
    assert _pairs(run)["T001_converted"] == (True, True)

def test_direct_pair_unmapped_does_not_claim_trial(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_native", 22)
    _session(run / "sessions/T001_t1_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    _map(run, [_entry("T001_t1_saved", "T001_converted")])
    pairs = _pairs(run)
    assert pairs["T001_native"] == (True, True)
    assert pairs["T001_converted"] == (True, True)

def test_direct_pair_windows_separator_blocks_worker(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_native", 22)
    _session(run / "sessions/T001_t1_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    direct = {"task_id": "T001", "trial": 1, "session_file": "sessions\\T001_native.session.jsonl", "trace_file": "T001_native.jsonl"}
    _map(run, [direct, _entry("T001_t1_saved", "T001_converted")])
    assert _pairs(run)["T001_converted"] == (False, True)

def test_direct_pair_mixed_separators_blocks_worker(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_native", 22)
    _session(run / "sessions/T001_t1_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    direct = {"task_id": "T001", "trial": 1, "session_file": "sessions\\T001_native.session.jsonl", "trace_file": ".\\T001_native.jsonl"}
    worker = {"task_id": "T001", "trial": 1, "session_file": "sessions\\T001_t1_saved.session.jsonl", "trace_file": "T001_converted.jsonl"}
    _map(run, [direct, worker])
    assert _pairs(run)["T001_converted"] == (False, True)

def test_two_direct_pairs_different_trials_allow_workers(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_one", 21)
    _pair(run, "T001_two", 22)
    _session(run / "sessions/T001_t3_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    _map(run, [_entry("T001_one", "T001_one", trial=1), _entry("T001_two", "T001_two", trial=2), _entry("T001_t3_saved", "T001_converted", trial=3)])
    assert _pairs(run)["T001_converted"] == (True, True)

def test_two_direct_pairs_same_trial_block_workers(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_one", 21)
    _pair(run, "T001_two", 22)
    _session(run / "sessions/T001_t1_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    _map(run, [_entry("T001_one", "T001_one", trial=1), _entry("T001_two", "T001_two", trial=1), _entry("T001_t1_saved", "T001_converted", trial=1)])
    assert _pairs(run)["T001_converted"] == (False, True)

def test_invalid_direct_trial_does_not_claim_worker(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_native", 22)
    _session(run / "sessions/T001_t1_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    direct = {"task_id": "T001", "trial": 0, "session_file": "sessions/T001_native.session.jsonl", "trace_file": "T001_native.jsonl"}
    _map(run, [direct, _entry("T001_t1_saved", "T001_converted")])
    assert _pairs(run)["T001_converted"] == (True, True)

def test_missing_direct_trial_does_not_claim_worker(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_native", 22)
    _session(run / "sessions/T001_t1_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    direct = {"task_id": "T001", "session_file": "sessions/T001_native.session.jsonl", "trace_file": "T001_native.jsonl"}
    _map(run, [direct, _entry("T001_t1_saved", "T001_converted")])
    assert _pairs(run)["T001_converted"] == (True, True)

def test_direct_entry_with_other_task_does_not_block_worker(tmp_path):
    run = _run_dir(tmp_path)
    _pair(run, "T001_native", 22)
    _session(run / "sessions/T001_t1_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    _map(run, [_entry("T001_native", "T001_native", task="T002"), _entry("T001_t1_saved", "T001_converted")])
    assert _pairs(run)["T001_converted"] == (True, True)

def test_entry_claims_complete_pair_true_same_pair():
    pair = ("T001_native", Path("sessions/T001_native.session.jsonl"), Path("T001_native.jsonl"))
    sessions, traces = AUDIT._complete_pair_paths([pair])
    assert AUDIT._entry_claims_complete_pair("sessions/T001_native.session.jsonl", "T001_native.jsonl", sessions, traces) is True

def test_entry_claims_complete_pair_false_different_pairs():
    first = ("T001_one", Path("sessions/T001_one.session.jsonl"), Path("T001_one.jsonl"))
    second = ("T001_two", Path("sessions/T001_two.session.jsonl"), Path("T001_two.jsonl"))
    sessions, traces = AUDIT._complete_pair_paths([first, second])
    assert AUDIT._entry_claims_complete_pair("sessions/T001_one.session.jsonl", "T001_two.jsonl", sessions, traces) is False

def test_entry_claims_complete_pair_false_missing_session():
    pair = ("T001_native", Path("sessions/T001_native.session.jsonl"), Path("T001_native.jsonl"))
    sessions, traces = AUDIT._complete_pair_paths([pair])
    assert AUDIT._entry_claims_complete_pair("sessions/missing.session.jsonl", "T001_native.jsonl", sessions, traces) is False

def test_entry_claims_complete_pair_false_missing_trace():
    pair = ("T001_native", Path("sessions/T001_native.session.jsonl"), Path("T001_native.jsonl"))
    sessions, traces = AUDIT._complete_pair_paths([pair])
    assert AUDIT._entry_claims_complete_pair("sessions/T001_native.session.jsonl", "missing.jsonl", sessions, traces) is False

def test_entry_task_trial_returns_owner():
    assert AUDIT._entry_task_trial({"task_id": "T001", "trial": 2}) == ("T001", 2)

def test_entry_task_trial_rejects_bool_trial():
    assert AUDIT._entry_task_trial({"task_id": "T001", "trial": True}) is None

def test_entry_task_trial_rejects_zero_trial():
    assert AUDIT._entry_task_trial({"task_id": "T001", "trial": 0}) is None

def test_entry_task_trial_rejects_blank_task():
    assert AUDIT._entry_task_trial({"task_id": "  ", "trial": 1}) is None

def test_complete_pair_paths_indexes_complete_pair():
    pair = ("T001_native", Path("sessions/T001_native.session.jsonl"), Path("T001_native.jsonl"))
    sessions, traces = AUDIT._complete_pair_paths([pair])
    assert sessions["sessions/T001_native.session.jsonl"] == traces["T001_native.jsonl"]

def test_complete_pair_paths_skips_incomplete_pair():
    pair = ("T001_native", Path("sessions/T001_native.session.jsonl"), None)
    sessions, traces = AUDIT._complete_pair_paths([pair])
    assert sessions == {} and traces == {}
