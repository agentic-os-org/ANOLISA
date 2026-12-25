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

import hashlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from ce_runner import batch_resume, batch_runner


def _task(root: Path, directory: str, content: str) -> Path:
    path = root / directory
    path.mkdir(parents=True)
    (path / "task.yaml").write_text(content, encoding="utf-8")
    return path


def _run_selected(
    root: Path,
    names: str | None,
    monkeypatch: pytest.MonkeyPatch,
    tasks_file: Path | None = None,
) -> Mock:
    args = SimpleNamespace(
        tasks_dir=str(root),
        tag=None,
        parallel=2,
        config=None,
        timeout=60,
        trials=1,
        tasks_string=names,
        tasks_file=str(tasks_file) if tasks_file else None,
    )
    monkeypatch.setattr(batch_runner, "require_valid_config", lambda *args: None)
    gateway = Mock(
        side_effect=AssertionError("gateway queried before identity validation")
    )
    monkeypatch.setattr(batch_runner, "check_gateway", gateway)
    batch_runner.run_batch(args, lambda cfg: {}, lambda cfg: {}, lambda cfg: {}, Mock())
    return gateway


def test_duplicate_selection_is_rejected_before_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _task(tmp_path, "T001", "task_id: T001\n")
    with pytest.raises(SystemExit) as error:
        _run_selected(tmp_path, "T001,T001", monkeypatch)
    assert error.value.code == 1
    output = capsys.readouterr().out
    assert "Duplicate task selection" in output
    assert "T001" in output
    assert "--trials" in output


def test_different_yaml_paths_cannot_share_task_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _task(tmp_path, "T001", "task_id: shared\n")
    _task(tmp_path, "T002", "task_id: shared\n")
    with pytest.raises(SystemExit) as error:
        _run_selected(tmp_path, "T001,T002", monkeypatch)
    assert error.value.code == 1
    output = capsys.readouterr().out
    assert "Duplicate task_id 'shared'" in output
    assert "T001" in output and "T002" in output


@pytest.mark.parametrize(
    ("first_id", "second_id"),
    [
        ("T001", "t001"),
        ("T002_Demo", "t002_demo"),
    ],
)
def test_task_ids_with_same_worker_identity_are_rejected_before_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    first_id: str,
    second_id: str,
) -> None:
    _task(tmp_path, "first", f"task_id: {first_id!r}\n")
    _task(tmp_path, "second", f"task_id: {second_id!r}\n")
    with pytest.raises(SystemExit) as error:
        _run_selected(tmp_path, "first,second", monkeypatch)
    assert error.value.code == 1
    output = capsys.readouterr().out
    assert "Duplicate ClawEval worker ID" in output
    assert str(tmp_path / "first" / "task.yaml") in output
    assert str(tmp_path / "second" / "task.yaml") in output


@pytest.mark.parametrize(
    ("first_id", "second_id"),
    [
        ("x" * 30, hashlib.md5(("x" * 30).encode(), usedforsecurity=False).hexdigest()[:22]),
        ("y" * 30, hashlib.md5(("y" * 30).encode(), usedforsecurity=False).hexdigest()[:24]),
    ],
)
def test_effective_mcp_key_collision_is_rejected_before_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    first_id: str,
    second_id: str,
) -> None:
    _task(tmp_path, "first", f"task_id: {first_id!r}\n")
    _task(tmp_path, "second", f"task_id: {second_id!r}\n")
    with pytest.raises(SystemExit) as error:
        _run_selected(tmp_path, "first,second", monkeypatch)
    assert error.value.code == 1
    output = capsys.readouterr().out
    assert "Duplicate effective MCP server key" in output
    assert str(tmp_path / "first" / "task.yaml") in output
    assert str(tmp_path / "second" / "task.yaml") in output


@pytest.mark.parametrize(
    ("first_id", "second_id"),
    [
        (
            "x" * 30,
            hashlib.md5(("x" * 30).encode(), usedforsecurity=False)
            .hexdigest()[:22]
            .upper(),
        ),
        (
            "y" * 30,
            hashlib.md5(("y" * 30).encode(), usedforsecurity=False)
            .hexdigest()[:24]
            .upper(),
        ),
    ],
)
def test_case_insensitive_effective_mcp_key_collision_is_rejected_before_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    first_id: str,
    second_id: str,
) -> None:
    _task(tmp_path, "first", f"task_id: {first_id!r}\n")
    _task(tmp_path, "second", f"task_id: {second_id!r}\n")
    with pytest.raises(SystemExit) as error:
        _run_selected(tmp_path, "first,second", monkeypatch)
    assert error.value.code == 1
    output = capsys.readouterr().out
    assert "Duplicate effective MCP server key" in output
    assert str(tmp_path / "first" / "task.yaml") in output
    assert str(tmp_path / "second" / "task.yaml") in output


@pytest.mark.parametrize("retry_failed", [False, True])
def test_resume_keeps_pending_collision_after_completed_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retry_failed: bool,
) -> None:
    _task(tmp_path, "first", "task_id: T001\n")
    _task(tmp_path, "second", "task_id: t001\n")
    trace = tmp_path / "trace"
    completed = {
        "trial": 1, "passed": True, "task_score": 1.0, "wall_time_s": 1.0,
        "completion": 1.0, "robustness": 1.0, "communication": 1.0, "safety": 1.0,
    }
    batch_resume.write_batch_checkpoint(
        trace,
        [{"task_id": "T001", "trial": completed}],
        task_meta={"T001": {"task_name": "first"}, "t001": {"task_name": "second"}},
        trials_per_task=1,
        chunk_size=1,
        n_chunks=2,
    )
    before = {path.name: path.read_bytes() for path in trace.iterdir()}
    monkeypatch.setattr(batch_runner, "require_valid_config", lambda *args: None)
    gateway = Mock(side_effect=AssertionError("gateway boundary"))
    monkeypatch.setattr(batch_runner, "check_gateway", gateway)
    args = SimpleNamespace(
        tasks_dir=str(tmp_path),
        tag=None,
        parallel=1,
        chunk_size=1,
        config=None,
        timeout=60,
        trials=1,
        tasks_string="first,second",
        tasks_file=None,
        resume_from=str(trace),
        retry_failed=retry_failed,
    )

    with pytest.raises(AssertionError, match="gateway boundary"):
        batch_runner.run_batch(
            args, lambda cfg: {}, lambda cfg: {}, lambda cfg: {}, Mock()
        )

    gateway.assert_called_once()
    assert {path.name: path.read_bytes() for path in trace.iterdir()} == before


def test_resume_rejects_worker_collision_among_pending_tasks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _task(tmp_path, "first", "task_id: T001\n")
    _task(tmp_path, "second", "task_id: t001\n")
    trace = tmp_path / "trace"
    batch_resume.write_batch_checkpoint(
        trace,
        [],
        task_meta={"T001": {"task_name": "first"}, "t001": {"task_name": "second"}},
        trials_per_task=1,
        chunk_size=2,
        n_chunks=1,
    )
    before = {path.name: path.read_bytes() for path in trace.iterdir()}
    monkeypatch.setattr(batch_runner, "require_valid_config", lambda *args: None)
    gateway = Mock(side_effect=AssertionError("gateway queried before validation"))
    monkeypatch.setattr(batch_runner, "check_gateway", gateway)
    args = SimpleNamespace(
        tasks_dir=str(tmp_path),
        tag=None,
        parallel=2,
        chunk_size=2,
        config=None,
        timeout=60,
        trials=1,
        tasks_string="first,second",
        tasks_file=None,
        resume_from=str(trace),
        retry_failed=False,
    )

    with pytest.raises(SystemExit) as error:
        batch_runner.run_batch(
            args, lambda cfg: {}, lambda cfg: {}, lambda cfg: {}, Mock()
        )

    assert error.value.code == 1
    output = capsys.readouterr().out
    assert "Duplicate ClawEval worker ID 'claweval-t001'" in output
    assert str(tmp_path / "first" / "task.yaml") in output
    assert str(tmp_path / "second" / "task.yaml") in output
    gateway.assert_not_called()
    assert {path.name: path.read_bytes() for path in trace.iterdir()} == before


def test_worker_collision_in_separate_chunks_is_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _task(tmp_path, "first", "task_id: T001\n")
    _task(tmp_path, "second", "task_id: t001\n")
    monkeypatch.setattr(batch_runner, "require_valid_config", lambda *args: None)
    gateway = Mock(side_effect=AssertionError("gateway boundary"))
    monkeypatch.setattr(batch_runner, "check_gateway", gateway)
    args = SimpleNamespace(
        tasks_dir=str(tmp_path),
        tag=None,
        parallel=1,
        chunk_size=1,
        config=None,
        timeout=60,
        trials=1,
        tasks_string="first,second",
        tasks_file=None,
    )

    with pytest.raises(AssertionError, match="gateway boundary"):
        batch_runner.run_batch(
            args, lambda cfg: {}, lambda cfg: {}, lambda cfg: {}, Mock()
        )

    gateway.assert_called_once()


@pytest.mark.parametrize(
    "content",
    ["task_name: missing\n", "task_id: null\n", "task_id: 42\n", "task_id: ' '\n"],
)
def test_missing_or_unusable_id_stops_before_gateway(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    content: str,
) -> None:
    _task(tmp_path, "T001", content)
    with pytest.raises(SystemExit) as error:
        _run_selected(tmp_path, "T001", monkeypatch)
    assert error.value.code == 1
    assert "nonempty string task_id" in capsys.readouterr().out


def test_invalid_yaml_stops_before_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _task(tmp_path, "T001", "task_id: [broken\n")
    with pytest.raises(SystemExit) as error:
        _run_selected(tmp_path, "T001", monkeypatch)
    assert error.value.code == 1
    assert "Invalid batch task inputs" in capsys.readouterr().out


def test_valid_task_order_and_metadata_are_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _task(
        tmp_path, "T002", "task_id: T002\ntask_name: second\ndifficulty: hard\n"
    )
    second = _task(tmp_path, "T001", "task_id: T001\n")
    with pytest.raises(AssertionError, match="gateway queried"):
        _run_selected(tmp_path, "T002,T001", monkeypatch)
    yamls, directory_map, metadata = batch_runner._collect_task_inputs(
        [str(first), str(second)]
    )
    assert yamls == [str(first / "task.yaml"), str(second / "task.yaml")]
    assert directory_map == {yamls[0]: str(first), yamls[1]: str(second)}
    for values in metadata.values():
        digest = values.pop("task_yaml_sha256")
        assert len(bytes.fromhex(digest)) == 32
    assert metadata == {
        "T002": {"task_name": "second", "difficulty": "hard"},
        "T001": {"task_name": "", "difficulty": ""},
    }


def test_duplicate_tasks_file_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _task(tmp_path, "T001", "task_id: T001\n")
    tasks_file = tmp_path / "tasks.txt"
    tasks_file.write_text("T001\nT001\n", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        _run_selected(tmp_path, None, monkeypatch, tasks_file)
    assert error.value.code == 1
    assert "Duplicate task selection" in capsys.readouterr().out


def test_directory_aliases_do_not_bypass_identity_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    original = _task(tmp_path, "T001", "task_id: T001\n")
    (tmp_path / "T001-alias").symlink_to(original, target_is_directory=True)
    with pytest.raises(SystemExit) as error:
        _run_selected(tmp_path, "T001,T001-alias", monkeypatch)
    assert error.value.code == 1
    assert "Duplicate task selection" in capsys.readouterr().out



@pytest.mark.parametrize(
    "failure", ["message", "future", "reset", "grade", "blank", "convert", "inner_grade"]
)
def test_worker_failures_keep_each_task_and_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from ce_runner import sandbox_helpers

    first = _task(tmp_path, "first", "task_id: T001\ntask_name: First\n")
    second = _task(tmp_path, "second", "task_id: T002\ntask_name: Second\n")
    traces = tmp_path / "traces"
    traces.mkdir()
    args = SimpleNamespace(
        tasks_dir=str(tmp_path), tag=None, parallel=2, config=None,
        timeout=60, trials=2, skip_preflight=True,
    )

    real_load = batch_runner.load_task_yaml

    def load_task_yaml(path):
        if threading.current_thread() is not threading.main_thread():
            if failure == "future":
                raise TimeoutError()
            if failure == "message":
                raise OSError(f"unable to open {Path(path).parent.name}")
        return real_load(path)

    monkeypatch.setattr(batch_runner, "load_task_yaml", load_task_yaml)
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(traces))
    monkeypatch.setattr(batch_runner, "check_gateway", lambda _: 18789)
    monkeypatch.setattr(batch_runner, "restart_gateway", lambda *_: True)
    monkeypatch.setattr(batch_runner, "find_missing_fixtures", lambda _: {})
    slots = {
        str(path / "task.yaml"): dict(
            task_id=tid, agent_id="fixture", port_offset=0, sandbox_host_port=0,
            sandbox_runner=Mock(), task_def=SimpleNamespace(), sandbox_url="unused",
        )
        for path, tid in [(first, "T001"), (second, "T002")]
    }
    monkeypatch.setattr(batch_runner, "setup_parallel_workers", lambda *a, **kw: {"task_slots": slots})
    monkeypatch.setattr(batch_runner, "start_mock_services_with_offset", Mock())
    reset = Mock(side_effect=TimeoutError() if failure == "reset" else None)
    monkeypatch.setattr(batch_runner, "reset_services_with_offset", reset)
    monkeypatch.setattr("ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "absent"))
    monkeypatch.setattr(sandbox_helpers, "start_sandbox_container", Mock())
    monkeypatch.setattr(sandbox_helpers, "stop_sandbox_container", Mock())
    session = tmp_path / "fixture.jsonl"
    session.write_text("{}")
    monkeypatch.setattr(batch_runner, "run_agent", Mock(return_value=str(session)))
    monkeypatch.setattr(batch_runner, "fetch_audit_data", Mock(return_value={}))
    monkeypatch.setattr(batch_runner, "collect_env_snapshot", Mock(return_value={}))
    monkeypatch.setattr(batch_runner, "save_env_snapshot", Mock(return_value=None))
    grade = Mock(side_effect=TimeoutError("  " if failure == "blank" else ""))
    if failure in ("convert", "inner_grade"):
        # Exercise the real wrapper, which returns errors before the future sees them.
        convert = Mock(return_value=True)
        if failure == "convert":
            convert.side_effect = TimeoutError("  ")
        monkeypatch.setattr("ce_runner.pipeline.phase_convert", convert)
        monkeypatch.setattr("ce_runner.pipeline.archive_session_alongside_trace", Mock(return_value=""))
        monkeypatch.setattr("ce_runner.pipeline.phase_grade", grade)
    else:
        monkeypatch.setattr(batch_runner, "convert_and_grade_sandbox", grade)
    monkeypatch.setattr(batch_runner, "atexit", Mock())
    for name in (
        "require_valid_config", "ensure_user_session_persistent", "stop_gateway",
        "cleanup_mock_services", "kill_mcp_bridges", "cleanup_parallel_workers",
        "reap_orphan_agent_processes",
    ):
        monkeypatch.setattr(batch_runner, name, Mock())
    monkeypatch.setattr(batch_runner.time, "sleep", lambda _: None)

    batch_runner.run_batch(
        args,
        lambda _: {"model": "judge", "base_url": "https://example.invalid"},
        lambda _: {"model_id": "agent", "base_url": "https://example.invalid"},
        lambda _: {},
        lambda *a, **kw: [str(first), str(second)],
    )

    results = json.loads((traces / "batch_results.json").read_text(encoding="utf-8"))
    by_id = {result["task_id"]: result for result in results}
    assert set(by_id) == {"T001", "T002"}
    for task_id, directory in [("T001", "first"), ("T002", "second")]:
        result = by_id[task_id]
        assert result["task_name"] == directory.title()
        assert [trial["trial"] for trial in result["trials"]] == [1, 2]
        expected = f"unable to open {directory}" if failure == "message" else "TimeoutError"
        assert {trial["error"] for trial in result["trials"]} == {expected}
    assert grade.call_count == (4 if failure in ("grade", "blank", "inner_grade") else 0)

    summary = json.loads((traces / "batch_summary.json").read_text(encoding="utf-8"))
    assert summary["tasks"] == 2
    assert summary["errored"] == 2


def _run_service_trials(tmp_path, monkeypatch, task, trials):
    from ce_runner import sandbox_helpers

    traces = tmp_path / "traces"
    traces.mkdir()
    source = tmp_path / "original.jsonl"
    source.write_text('{"type":"session"}\n', encoding="utf-8")
    args = SimpleNamespace(
        tasks_dir=str(tmp_path),
        tag=None,
        parallel=1,
        config=None,
        timeout=60,
        trials=trials,
        skip_preflight=True,
    )
    slot = dict(
        task_id="T001",
        agent_id="fixture",
        port_offset=0,
        sandbox_host_port=0,
        sandbox_runner=Mock(),
        task_def=SimpleNamespace(),
        sandbox_url="unused",
    )
    monkeypatch.setattr(
        batch_runner,
        "setup_parallel_workers",
        lambda *a, **kw: {"task_slots": {str(task / "task.yaml"): slot}},
    )
    monkeypatch.setattr(batch_runner, "make_trace_dir", lambda _: str(traces))
    monkeypatch.setattr(batch_runner, "check_gateway", lambda _: 18789)
    monkeypatch.setattr(batch_runner, "restart_gateway", lambda *_: True)
    monkeypatch.setattr(batch_runner, "find_missing_fixtures", lambda _: {})
    monkeypatch.setattr(batch_runner, "run_agent", Mock(return_value=str(source)))
    monkeypatch.setattr(batch_runner, "collect_env_snapshot", lambda *a: {})
    monkeypatch.setattr(batch_runner, "save_env_snapshot", lambda *a: None)
    monkeypatch.setattr(
        "ce_runner._common._agent_sessions_dir", lambda _: str(tmp_path / "absent")
    )
    for name in (
        "require_valid_config",
        "ensure_user_session_persistent",
        "stop_gateway",
        "cleanup_mock_services",
        "kill_mcp_bridges",
        "cleanup_parallel_workers",
        "reap_orphan_agent_processes",
        "start_mock_services_with_offset",
    ):
        monkeypatch.setattr(batch_runner, name, Mock())
    monkeypatch.setattr(sandbox_helpers, "start_sandbox_container", Mock())
    monkeypatch.setattr(sandbox_helpers, "stop_sandbox_container", Mock())
    monkeypatch.setattr(
        "ce_runner.pipeline.phase_grade", lambda *a, **kw: {"passed": True}
    )
    batch_runner.run_batch(
        args,
        lambda _: {"model": "judge", "base_url": "unused"},
        lambda _: {"model_id": "agent", "base_url": "unused"},
        lambda _: {},
        lambda *a, **kw: [str(task)],
    )
    return traces


@pytest.mark.parametrize("capture", [{}, {"service": {"trial": "captured"}}])
def test_empty_audit_capture_stays_bound_to_trial(tmp_path, monkeypatch, capture):
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Service(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(204)
            self.end_headers()

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"trial":"later"}')

    server = HTTPServer(("127.0.0.1", 0), Service)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    endpoint = f"http://127.0.0.1:{server.server_port}/service/reset"
    task = _task(
        tmp_path,
        "first",
        f"task_id: T001\nservices:\n  - name: service\n    reset_endpoint: {endpoint}\n",
    )
    monkeypatch.setattr(batch_runner, "fetch_audit_data", lambda *a, **kw: capture)
    worker.start()
    try:
        traces = _run_service_trials(tmp_path, monkeypatch, task, trials=1)
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
    (trace,) = traces.glob("T001_*.jsonl")
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    assert {
        e["service_name"]: e["audit_data"]
        for e in events
        if e["type"] == "audit_snapshot"
    } == capture


def test_resume_retries_only_failed_required_audits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ce_runner import sandbox_helpers

    task = _task(
        tmp_path,
        "first",
        "task_id: T001\nservices:\n  - name: calendar\n"
        "    reset_endpoint: http://localhost:9101/calendar/reset\n"
        "expected_actions:\n  - service: calendar\n    action_key: created_events\n",
    )
    request = httpx.Request("GET", "http://localhost:9101/calendar/audit")
    get = Mock(
        side_effect=[
            httpx.Response(200, request=request, json={"created_events": []}),
            httpx.Response(503, request=request),
            httpx.ReadTimeout(""),
            httpx.Response(200, request=request, content=b'{"created_events":'),
            httpx.Response(200, request=request, content=b"null"),
            httpx.Response(200, request=request, json={"created_events": [{}]}),
        ]
    )
    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(httpx, "post", Mock(return_value=httpx.Response(204)))

    traces = _run_service_trials(tmp_path, monkeypatch, task, trials=6)
    retained, pending = batch_resume.load_resume_state(
        traces, ["T001"], 6, retry_failed=True
    )
    assert pending == {"T001": [2, 3, 4, 5]}
    assert [entry["trial"]["trial"] for entry in retained] == [1, 6]
    (result,) = json.loads((traces / "batch_results.json").read_text(encoding="utf-8"))
    for trial, reason in zip(
        result["trials"][1:5],
        ("503", "ReadTimeout", "JSONDecodeError", "object"),
        strict=True,
    ):
        assert "calendar" in trial["error"] and reason in trial["error"]
        assert not trial.get("trace_file")
        (saved,) = (traces / "sessions").glob(f"T001_t{trial['trial']}_*.session.jsonl")
        assert saved.read_bytes() == (tmp_path / "original.jsonl").read_bytes()
    assert get.call_count == sandbox_helpers.stop_sandbox_container.call_count == 6
    assert len(list(traces.glob("T001_*.jsonl"))) == 2


def test_failed_resets_do_not_grade_previous_trial_state(tmp_path, monkeypatch):
    from ce_runner import parallel, sandbox_helpers

    task = _task(
        tmp_path,
        "first",
        "task_id: T001\nservices:\n  - name: no_reset\n  - name: calendar\n"
        "    reset_endpoint: http://localhost:9101/calendar/reset\n",
    )
    post = Mock(
        side_effect=[
            httpx.Response(204),
            httpx.Response(302),
            httpx.Response(503),
            httpx.ReadTimeout(""),
            httpx.ConnectError(""),
            httpx.Response(200),
        ]
    )
    monkeypatch.setattr(parallel.httpx, "post", post)
    capture = Mock(return_value={"calendar": {"created_events": []}})
    monkeypatch.setattr(batch_runner, "fetch_audit_data", capture)

    traces = _run_service_trials(tmp_path, monkeypatch, task, trials=6)

    (result,) = json.loads((traces / "batch_results.json").read_text(encoding="utf-8"))
    trials = result["trials"]
    assert [t["trial"] for t in trials] == [1, 2, 3, 4, 5, 6]
    assert [t["passed"] for t in trials] == [True, False, False, False, False, True]
    for trial, reason in zip(
        trials[1:5], ("302", "503", "ReadTimeout", "ConnectError"), strict=True
    ):
        assert "calendar" in trial["error"] and reason in trial["error"]
        assert not trial.get("trace_file")
    assert post.call_count == 6
    assert sandbox_helpers.start_sandbox_container.call_count == 2
    assert batch_runner.run_agent.call_count == capture.call_count == 2
    assert len(list(traces.glob("T001_*.jsonl"))) == 2


def test_single_task_reset_still_allows_a_cold_start(tmp_path, monkeypatch):
    from ce_runner import infra, parallel

    task = _task(
        tmp_path,
        "cold",
        "services:\n  - name: calendar\n"
        "    reset_endpoint: http://localhost:9101/calendar/reset\n",
    )
    post = Mock(side_effect=httpx.ConnectError("not started"))
    monkeypatch.setattr(parallel.httpx, "post", post)
    infra.reset_services(str(task / "task.yaml"))
    post.assert_called_once()
