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

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from swe_runner.trace_extraction import recording


def test_concurrent_recorders_preserve_every_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workers = 12
    barrier = threading.Barrier(workers)
    local = threading.local()
    original_next = recording._next_trace_file

    def synchronized_next(issue_dir: Path) -> Path:
        path = original_next(issue_dir)
        if not getattr(local, "ready", False):
            local.ready = True
            barrier.wait(timeout=10)
        return path

    monkeypatch.setattr(recording, "_next_trace_file", synchronized_next)
    payloads = [{"session_id": f"session-{index}", "text": "完整响应"} for index in range(workers)]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        paths = list(pool.map(lambda payload: recording._write_trace_file("case-1", tmp_path, payload), payloads))

    assert len(set(paths)) == workers
    assert len(list((tmp_path / "case-1").glob("trace*.json"))) == workers
    saved = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
    assert sorted(saved, key=lambda value: value["session_id"]) == sorted(
        payloads, key=lambda value: value["session_id"]
    )


def test_existing_and_sequential_traces_keep_numbering(tmp_path: Path) -> None:
    directory = tmp_path / "case-1"
    directory.mkdir()
    original = '{"session_id":"existing"}'
    (directory / "trace1.json").write_text(original, encoding="utf-8")
    (directory / "trace9.json").write_text("{}", encoding="utf-8")
    (directory / "trace-not-numbered.json").write_text("{}", encoding="utf-8")
    first = recording._write_trace_file("case-1", tmp_path, {"session_id": "first"})
    second = recording._write_trace_file("case-1", tmp_path, {"session_id": "second"})
    assert (first.name, second.name) == ("trace10.json", "trace11.json")
    assert (directory / "trace1.json").read_text(encoding="utf-8") == original


@pytest.mark.parametrize("bound", [False, True])
def test_window_scans_each_directory_once_and_retries_a_taken_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bound: bool
) -> None:
    sessions = tmp_path / "profile/agents/case-1/sessions"
    sessions.mkdir(parents=True)
    ids = {f"attempt-{i}" for i in range(8)}
    for sid in ids:
        (sessions / f"{sid}.jsonl").write_text(
            json.dumps({"type": "message", "message": {"role": "assistant", "content": "done", "usage": {"input": 1}}})
            + "\n",
            encoding="utf-8",
        )
    root = tmp_path / "traces"
    directory = root / "case-1"
    directory.mkdir(parents=True)
    (directory / "trace7.json").write_text("{}", encoding="utf-8")
    scans: list[Path] = []
    original_next = recording._next_trace_file
    publish = recording._publish_trace

    def scan(path: Path) -> Path:
        scans.append(path)
        return original_next(path)

    def race(staged: Path, target: Path) -> None:
        if target.name == "trace9.json":
            target.write_text('{"session_id":"other"}', encoding="utf-8")
        publish(staged, target)

    monkeypatch.setattr(recording, "_next_trace_file", scan)
    monkeypatch.setattr(recording, "_publish_trace", race)
    recorder = recording.OpenClawJsonlTraceRecorder(profile_dirs=[tmp_path / "profile"])
    paths = recorder.record_window(
        start_ns=0,
        end_ns=1,
        trace_root=root,
        session_ids=ids,
        session_instances=dict.fromkeys(ids, "case-1") if bound else None,
    )
    assert [path.name for path in paths] == [f"trace{i}.json" for i in [8, *range(10, 17)]]
    assert {json.loads(p.read_text(encoding="utf-8"))["session_id"] for p in paths} == ids
    assert json.loads((directory / "trace9.json").read_text(encoding="utf-8"))["session_id"] == "other"
    assert scans == [directory]

    (directory / "trace30.json").write_text("{}", encoding="utf-8")
    again = recorder.record_window(start_ns=0, end_ns=1, trace_root=root, session_ids={"attempt-0"})
    assert again == [directory / "trace31.json"]
    assert scans == [directory, directory]


def test_file_errors_propagate_without_retrying(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def denied(*args: object, **kwargs: object) -> None:
        nonlocal calls
        calls += 1
        raise PermissionError("denied")

    monkeypatch.setattr("builtins.open", denied)
    with pytest.raises(PermissionError, match="denied"):
        recording._write_trace_file("case-1", tmp_path, {})
    assert calls == 1
