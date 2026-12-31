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


def test_interrupted_output_keeps_previous_analysis_usable_and_can_retry(
    session, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, previous, recorder = session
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
