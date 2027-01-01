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

"""Recording and offline analysis can operate on the same numbered trace tree."""

import errno
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from swe_runner.trace_extraction.analysis import analyze_trace_files
from swe_runner.trace_extraction.recording import OpenClawJsonlTraceRecorder


@pytest.fixture
def session(tmp_path: Path):
    profile = tmp_path / "profile"
    source = profile / "agents/case-a/sessions/attempt.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text(
        json.dumps({"type": "message", "message": {"role": "assistant", "content": "done", "usage": {"input": 17}}})
        + "\n",
        encoding="utf-8",
    )
    root = tmp_path / "traces"
    previous = root / "case-a/trace1.json"
    previous.parent.mkdir(parents=True)
    previous.write_text('{"session_id":"previous","total_input_tokens":11}', encoding="utf-8")
    recorder = OpenClawJsonlTraceRecorder(profile_dirs=[profile])
    return root, previous, recorder


def test_live_analysis_sees_only_finished_sessions(session, monkeypatch: pytest.MonkeyPatch) -> None:
    root, previous, recorder = session
    dumping, resume = Event(), Event()
    original_dump = json.dump

    def pause_after_prefix(value, handle, **kwargs):
        # A whitespace prefix is legal in the finished document but cannot be
        # analyzed as a document by itself.
        handle.write(" ")
        handle.flush()
        dumping.set()
        assert resume.wait(10)
        original_dump(value, handle, **kwargs)

    monkeypatch.setattr(json, "dump", pause_after_prefix)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(recorder.record_window, start_ns=0, end_ns=10, trace_root=root)
        try:
            assert dumping.wait(10)
            details, _ = analyze_trace_files(root)
            assert [row["task_id"] for row in details] == ["previous"]
        finally:
            resume.set()
        (published,) = future.result(timeout=10)

    assert published.name == "trace2.json"
    assert previous.exists()
    details, summary = analyze_trace_files(root)
    assert {row["total_input_tokens"] for row in details} == {11, 17}
    assert summary[0]["execution_count"] == 2


def test_reused_recorder_finds_new_sessions_with_a_profile_iterator(session, tmp_path: Path) -> None:
    root, _, _ = session
    profile = tmp_path / "profile"
    recorder = OpenClawJsonlTraceRecorder(profile_dirs=iter([profile]))
    sessions = profile / "agents/case-a/sessions"

    (first,) = recorder.record_window(start_ns=0, end_ns=10, trace_root=root, session_ids={"attempt"})
    assert json.loads(first.read_bytes())["session_id"] == "attempt"

    (sessions / "later.jsonl").write_bytes((sessions / "attempt.jsonl").read_bytes())
    (second,) = recorder.record_window(start_ns=0, end_ns=10, trace_root=root, session_ids={"later"})
    assert json.loads(second.read_bytes())["session_id"] == "later"


@pytest.mark.parametrize("use_generator", [False, True])
def test_interrupted_output_keeps_previous_analysis_usable_and_can_retry(
    session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, use_generator: bool
) -> None:
    root, previous, recorder = session
    if use_generator:
        recorder = OpenClawJsonlTraceRecorder(profile_dirs=tmp_path.glob("profile"))
    before = previous.read_bytes()

    def interrupted(value, handle, **kwargs):
        handle.write('{"session_id":')
        handle.flush()
        raise OSError("volume full")

    with monkeypatch.context() as patch:
        patch.setattr(json, "dump", interrupted)
        with pytest.raises(OSError, match="volume full"):
            recorder.record_window(start_ns=0, end_ns=10, trace_root=root)

    assert previous.read_bytes() == before
    assert list(previous.parent.iterdir()) == [previous]
    assert analyze_trace_files(root)[1][0]["execution_count"] == 1
    (saved,) = recorder.record_window(start_ns=0, end_ns=10, trace_root=root)
    assert saved.name == "trace2.json"
    assert json.loads(saved.read_bytes())["total_input_tokens"] == 17


def test_concurrent_publication_without_hard_links_skips_stranded_reservation(session, monkeypatch) -> None:
    root, previous, recorder = session
    stranded = previous.parent / ".trace2.json.pending"
    stranded.mkdir()
    before = previous.read_bytes()

    def unsupported_link(source, destination):
        raise OSError(errno.EOPNOTSUPP, "hard links unavailable")

    monkeypatch.setattr("os.link", unsupported_link)
    with ThreadPoolExecutor(max_workers=5) as pool:
        runs = [pool.submit(recorder.record_window, start_ns=0, end_ns=10, trace_root=root) for _ in range(5)]
    paths = [run.result()[0] for run in runs]

    assert {path.name for path in paths} == {f"trace{number}.json" for number in range(3, 8)}
    assert previous.read_bytes() == before
    assert stranded.is_dir()
    assert analyze_trace_files(root)[1][0]["execution_count"] == 6


@pytest.fixture
def window(session, tmp_path: Path):
    source = tmp_path / "profile/agents/case-a/sessions/attempt.jsonl"
    for name in ("second.jsonl", "third.jsonl"):
        source.with_name(name).write_bytes(source.read_bytes())
    return session


@pytest.mark.parametrize("fallback", [False, True])
def test_late_publication_failure_allows_retry(window, monkeypatch: pytest.MonkeyPatch, fallback: bool) -> None:
    root, previous, recorder = window
    before = previous.read_bytes()
    link = os.link

    def fail_third(source: Path, target: Path) -> None:
        if target.name == "trace4.json":
            raise OSError(errno.ENOSPC, "volume full")
        if fallback:
            raise OSError(errno.EOPNOTSUPP, "hard links unavailable")
        link(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", fail_third)
        with pytest.raises(OSError, match="volume full"):
            recorder.record_window(start_ns=0, end_ns=10, trace_root=root)

    assert list(previous.parent.iterdir()) == [previous]
    assert previous.read_bytes() == before
    recorder.record_window(start_ns=0, end_ns=10, trace_root=root)
    details, summary = analyze_trace_files(root)
    assert summary[0]["execution_count"] == 4
    assert sum(row["total_input_tokens"] for row in details) == 11 + 3 * 17


@pytest.mark.parametrize("change", ["replace", "deny"])
def test_rollback_keeps_foreign_traces_and_reports_leftovers(
    window, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, change: str
) -> None:
    root, previous, recorder = window
    first = previous.with_name("trace2.json")
    other = previous.with_name("trace3.json")
    second = previous.with_name("trace4.json")
    link, unlink = os.link, Path.unlink

    def race(source: Path, target: Path) -> None:
        if target == other:
            other.write_text("concurrent", encoding="utf-8")
        if target.name == "trace5.json":
            if change == "replace":
                replacement = second.with_suffix(".tmp")
                replacement.write_text("replacement", encoding="utf-8")
                replacement.replace(second)
            raise OSError(errno.ENOSPC, "volume full")
        link(source, target)

    def guarded_unlink(path: Path, missing_ok: bool = False) -> None:
        if path == second and change == "deny":
            raise PermissionError("busy")
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", race)
        patch.setattr(Path, "unlink", guarded_unlink)
        with pytest.raises(OSError, match="volume full") as failure:
            recorder.record_window(start_ns=0, end_ns=10, trace_root=root)

    assert failure.value.errno == errno.ENOSPC
    assert not first.exists()
    assert set(previous.parent.iterdir()) == {previous, other, second}
    assert other.read_text(encoding="utf-8") == "concurrent"
    assert str(second) in caplog.text
    if change == "replace":
        assert second.read_text(encoding="utf-8") == "replacement"


def test_stranded_reservation_does_not_hide_a_published_trace(
    window, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, previous, recorder = window
    reservation = previous.with_name(".trace2.json.pending")
    rmdir = Path.rmdir

    def fail_later(source: Path, target: Path) -> None:
        if target.name == "trace3.json":
            raise OSError(errno.ENOSPC, "volume full")
        raise OSError(errno.EOPNOTSUPP, "hard links unavailable")

    def strand(path: Path) -> None:
        if path == reservation:
            raise PermissionError("busy")
        rmdir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", fail_later)
        patch.setattr(Path, "rmdir", strand)
        with pytest.raises(OSError, match="volume full"):
            recorder.record_window(start_ns=0, end_ns=10, trace_root=root)

    assert str(reservation) in caplog.text
    assert set(previous.parent.iterdir()) == {previous, reservation}
