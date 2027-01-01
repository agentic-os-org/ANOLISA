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

"""Recording must preflight sessions without retaining every reconstructed trace."""

import json
import tracemalloc
from pathlib import Path
from typing import Any

import pytest

from swe_runner.trace_extraction.helpers import ExtractionError
from swe_runner.trace_extraction.openclaw_jsonl import iter_openclaw_jsonl_traces
from swe_runner.trace_extraction.recording import OpenClawJsonlTraceRecorder


def _write_session(
    profiles_root: Path,
    profile_name: str,
    session_id: str,
    *,
    prompt: str = "Issue ID: owner__repo-1",
    payload_chars: int = 0,
    bad_tail: bool = False,
) -> Path:
    folder = profiles_root / profile_name / "agents" / "agent" / "sessions"
    folder.mkdir(parents=True)
    path = folder / f"{session_id}.jsonl"
    rows = [
        {"type": "session", "id": session_id},
        {"role": "user", "content": prompt},
        {
            "role": "assistant",
            "usage": {"input": 11, "output": 2},
            "content": [{"type": "text", "text": "x" * payload_chars}],
        },
    ]
    text = "".join(json.dumps(row) + "\n" for row in rows)
    if bad_tail:
        text += json.dumps({"type": "session", "id": "other"}) + "\n"
        text += json.dumps({"role": "assistant", "usage": {"input": 1}}) + "\n"
    path.write_text(text, encoding="utf-8")
    return path


def test_summary_callers_keep_prompt_and_usage(tmp_path: Path) -> None:
    prompt = "Issue ID: owner__repo-1\nKeep this context"
    _write_session(tmp_path, "profile", "session", prompt=prompt)

    (summary,) = iter_openclaw_jsonl_traces(profiles_root=tmp_path, start_ns=0, end_ns=10**20, summary_only=True)

    assert summary["initial_user_message"] == prompt
    assert summary["total_input_tokens"] == 11
    assert "steps" not in summary


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("payload", ["reply", "prompt"])
def test_recorder_does_not_retain_all_session_payloads(tmp_path: Path, bound: bool, payload: str) -> None:
    profiles = tmp_path / "profiles"
    size = 128 * 1024
    suffix = "\n" + "x" * size if payload == "prompt" else ""
    for index in range(80):
        _write_session(
            profiles,
            f"profile-{index:03d}",
            f"s{index:03d}",
            prompt=f"Issue ID: owner__repo-{index:03d}{suffix}",
            payload_chars=size if payload == "reply" else 0,
        )
    recorder = OpenClawJsonlTraceRecorder(profiles_root=profiles)
    trace_root = tmp_path / "traces"
    bindings = {f"s{i:03d}": f"case-{i:03d}" for i in range(80)} if bound else None
    tracemalloc.start()
    try:
        recorded = recorder.record_window(
            start_ns=0,
            end_ns=10**20,
            trace_root=trace_root,
            session_ids=set(bindings) if bindings else None,
            session_instances=bindings,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(recorded) == 80
    # Retaining 80 prompts or replies would cost at least 10 MiB.
    assert peak < 8 * 1024 * 1024
    assert len(list(trace_root.rglob("trace*.json"))) == 80
    for path in recorded:
        data = json.loads(path.read_text(encoding="utf-8"))
        session = data["session_id"]
        issue = f"owner__repo-{session[1:]}"
        assert data["issue_id"] == (bindings[session] if bindings else issue)
        assert data["initial_user_message"] == f"Issue ID: {issue}{suffix}"


def test_bad_later_transcript_leaves_no_new_numbered_traces(tmp_path: Path) -> None:
    profiles = tmp_path / "profiles"
    _write_session(profiles, "profile-a", "good", prompt="Issue ID: owner__repo-1")
    _write_session(profiles, "profile-b", "bad", prompt="Issue ID: owner__repo-2", bad_tail=True)
    recorder = OpenClawJsonlTraceRecorder(profiles_root=profiles)
    trace_root = tmp_path / "traces"

    with pytest.raises(ExtractionError):
        recorder.record_window(start_ns=0, end_ns=10**20, trace_root=trace_root)

    assert not list(trace_root.rglob("trace*.json"))


def test_duplicate_session_binding_leaves_no_new_numbered_traces(tmp_path: Path) -> None:
    profiles = tmp_path / "profiles"
    _write_session(profiles, "profile-a", "same", prompt="Issue ID: owner__repo-1")
    _write_session(profiles, "profile-b", "same", prompt="Issue ID: owner__repo-2")
    recorder = OpenClawJsonlTraceRecorder(profiles_root=profiles)
    trace_root = tmp_path / "traces"

    with pytest.raises(ExtractionError, match="Multiple transcripts"):
        recorder.record_window(
            start_ns=0,
            end_ns=10**20,
            trace_root=trace_root,
            session_ids={"same"},
            session_instances={"same": "bound-instance"},
        )

    assert not list(trace_root.rglob("trace*.json"))


@pytest.mark.parametrize("change", ["other_session", "no_turns"])
def test_window_retry_does_not_double_count_earlier_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from swe_runner.trace_extraction import recording

    profiles = tmp_path / "profiles"
    _write_session(profiles, "profile-a", "first", prompt="Issue ID: owner__repo-1")
    last = _write_session(profiles, "profile-b", "last", prompt="Issue ID: owner__repo-2")
    original = last.read_text(encoding="utf-8")
    recorder = OpenClawJsonlTraceRecorder(profiles_root=profiles)
    root = tmp_path / "traces"
    previous = root / "owner__repo-1" / "trace1.json"
    previous.parent.mkdir(parents=True)
    previous.write_text("{}", encoding="utf-8")
    read = recording.reconstruct_openclaw_jsonl_session

    def refresh(path: Path, **kwargs: Any) -> dict[str, Any] | None:
        if path == last:
            replacement = original.replace('"last"', '"first"') if change == "other_session" else ""
            path.write_text(replacement, encoding="utf-8")
        return read(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(recording, "reconstruct_openclaw_jsonl_session", refresh)
        with pytest.raises(ExtractionError, match="changed while recording") as error:
            recorder.record_window(start_ns=0, end_ns=10**20, trace_root=root)
        assert str(last) in str(error.value)

    assert list(root.rglob("trace*.json")) == [previous]
    assert not list(root.rglob(".recording-*"))
    last.write_text(original, encoding="utf-8")
    files = recorder.record_window(start_ns=0, end_ns=10**20, trace_root=root)
    assert [(p.parent.name, p.name) for p in files] == [
        ("owner__repo-1", "trace2.json"),
        ("owner__repo-2", "trace1.json"),
    ]
    assert previous.read_text(encoding="utf-8") == "{}"


def test_transcript_changed_between_preflight_and_reconstruction_keeps_new_issue_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles = tmp_path / "profiles"
    session = _write_session(profiles, "profile-a", "changed", prompt="Issue ID: owner__repo-old")
    recorder = OpenClawJsonlTraceRecorder(profiles_root=profiles)
    trace_root = tmp_path / "traces"

    from swe_runner.trace_extraction import recording as recording_module

    original = recording_module.reconstruct_openclaw_jsonl_session

    def reconstruct_after_edit(path, **kwargs):
        path.write_text(
            path.read_text(encoding="utf-8").replace("owner__repo-old", "owner__repo-new"),
            encoding="utf-8",
        )
        return original(path, **kwargs)

    monkeypatch.setattr(recording_module, "reconstruct_openclaw_jsonl_session", reconstruct_after_edit)
    recorded = recorder.record_window(start_ns=0, end_ns=10**20, trace_root=trace_root)
    assert len(recorded) == 1
    assert recorded[0].parent.name == "owner__repo-new"
    data = json.loads(recorded[0].read_text(encoding="utf-8"))
    assert data["issue_id"] == "owner__repo-new"
    assert data["session_file"] == str(session)
