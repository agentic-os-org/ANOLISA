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

"""Session-map references use one lookup across Windows and POSIX separators."""

import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compare_session_trace_tokens.py"
SPEC = importlib.util.spec_from_file_location("audit_separators", SCRIPT)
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


def _map(run, entries):
    (run / "session_map.json").write_text(json.dumps({"entries": entries}), encoding="utf-8")


def _pairs(run):
    return {stem: (session is not None, trace is not None) for stem, session, trace in AUDIT.find_pairs(run)}


def _entry(session_file, trace_file="T001_converted.jsonl", task="T001", trial=1):
    return {"task_id": task, "trial": trial, "session_file": session_file, "trace_file": trace_file}

def test_windows_separator_pairs_worker_session(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl")
    _map(run, [_entry("sessions\\T001_t1_saved.session.jsonl")])
    pairs = _pairs(run)
    assert pairs == {"T001_converted": (True, True)}

def test_windows_separator_pairs_worker_trace_reference(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl")
    _map(run, [_entry("sessions/T001_t1_saved.session.jsonl", ".\\T001_converted.jsonl")])
    assert _pairs(run) == {"T001_converted": (True, True)}

def test_windows_separator_pairs_both_references(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl")
    _map(run, [_entry("sessions\\T001_t1_saved.session.jsonl", ".\\T001_converted.jsonl")])
    assert _pairs(run) == {"T001_converted": (True, True)}

def test_windows_separator_keeps_same_stem_priority(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_native.session.jsonl", 22)
    _trace(run / "T001_native.jsonl", 22)
    _session(run / "sessions/T001_t1_saved.session.jsonl", 11)
    _trace(run / "T001_converted.jsonl", 11)
    _map(run, [_entry("sessions\\T001_native.session.jsonl", "T001_native.jsonl"), _entry("sessions\\T001_t1_saved.session.jsonl")])
    pairs = _pairs(run)
    assert pairs["T001_native"] == (True, True)
    assert pairs["T001_t1_saved"] == (True, False)

def test_forward_slash_mapping_still_pairs(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl")
    _map(run, [_entry("sessions/T001_t1_saved.session.jsonl")])
    assert _pairs(run) == {"T001_converted": (True, True)}

def test_leading_dot_slash_mapping_pairs(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl")
    _map(run, [_entry("./sessions/T001_t1_saved.session.jsonl")])
    assert _pairs(run) == {"T001_converted": (True, True)}

def test_mapping_path_key_replaces_backslashes():
    assert AUDIT._mapping_path_key("sessions\\T001.session.jsonl") == "sessions/T001.session.jsonl"

def test_mapping_path_key_strips_leading_dot_slash():
    assert AUDIT._mapping_path_key("./sessions/T001.session.jsonl") == "sessions/T001.session.jsonl"

def test_mapping_path_key_strips_repeated_dot_slashes():
    assert AUDIT._mapping_path_key("././T001.jsonl") == "T001.jsonl"

def test_mapping_path_key_preserves_parent_reference():
    assert AUDIT._mapping_path_key("..\\outside.session.jsonl") == "../outside.session.jsonl"

def test_mapping_path_key_handles_empty_string():
    assert AUDIT._mapping_path_key("") == ""

def test_mapping_path_key_mixes_separators():
    assert AUDIT._mapping_path_key("sessions\\nested/T001.jsonl") == "sessions/nested/T001.jsonl"

def test_ambiguous_forward_and_windows_sources_block_join(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl")
    _map(run, [_entry("sessions/T001_t1_saved.session.jsonl"), _entry("sessions\\T001_t1_saved.session.jsonl")])
    pairs = _pairs(run)
    assert pairs["T001_converted"] == (False, True)
    assert pairs["T001_t1_saved"] == (True, False)

def test_ambiguous_forward_and_windows_traces_block_join(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl")
    _map(run, [_entry("sessions/T001_t1_saved.session.jsonl"), _entry("sessions/T001_t1_saved.session.jsonl", ".\\T001_converted.jsonl")])
    pairs = _pairs(run)
    assert pairs["T001_converted"] == (False, True)
    assert pairs["T001_t1_saved"] == (True, False)

def test_duplicate_windows_separator_entries_block_join(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl")
    _map(run, [_entry("sessions\\T001_t1_saved.session.jsonl"), _entry("sessions\\T001_t1_saved.session.jsonl")])
    pairs = _pairs(run)
    assert pairs["T001_converted"] == (False, True)

def test_windows_separator_external_path_stays_unmatched(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl")
    _map(run, [_entry("..\\outside.session.jsonl")])
    pairs = _pairs(run)
    assert pairs["T001_converted"] == (False, True)
    assert pairs["T001_t1_saved"] == (True, False)

def test_windows_separator_requires_positive_trial(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t0_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl")
    _map(run, [_entry("sessions\\T001_t0_saved.session.jsonl", trial=0)])
    pairs = _pairs(run)
    assert pairs["T001_converted"] == (False, True)

def test_windows_separator_requires_matching_task_suffix(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl")
    _map(run, [_entry("sessions\\T001_t1_saved.session.jsonl", task="T002")])
    pairs = _pairs(run)
    assert pairs["T001_converted"] == (False, True)

def test_windows_separator_requires_header_task_match(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl", task="T002")
    _map(run, [_entry("sessions\\T001_t1_saved.session.jsonl")])
    pairs = _pairs(run)
    assert pairs["T001_converted"] == (False, True)

def test_windows_separator_pairs_with_matching_header_task(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl", task="T001")
    _map(run, [_entry("sessions\\T001_t1_saved.session.jsonl")])
    assert _pairs(run) == {"T001_converted": (True, True)}

def test_windows_separator_pairs_after_run_rename(tmp_path):
    run = _run_dir(tmp_path)
    _session(run / "sessions/T001_t1_saved.session.jsonl")
    _trace(run / "T001_converted.jsonl")
    _map(run, [_entry("sessions\\T001_t1_saved.session.jsonl")])
    moved = run.rename(tmp_path / "moved")
    assert _pairs(moved) == {"T001_converted": (True, True)}
