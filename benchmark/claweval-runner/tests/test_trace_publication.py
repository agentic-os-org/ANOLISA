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


"""Conversion must preserve its inputs and publish only complete trace files."""

import json
import os
import subprocess
import sys

import pytest

from ce_runner import session_trace_converter as converter


@pytest.fixture
def inputs(tmp_path):
    session = tmp_path / "original.jsonl"
    session.write_text(
        '{"type":"session","id":"original-session"}\n'
        '{"type":"message","message":{"role":"assistant","content":"ready"}}\n',
        encoding="utf-8",
    )
    task = tmp_path / "task.yaml"
    task.write_text("task_id: T001\n", encoding="utf-8")
    audit = tmp_path / "audit.json"
    audit.write_text('{"calendar":{"calls":[]}}', encoding="utf-8")
    return session, task, audit


def convert(inputs, output):
    session, task, audit = inputs
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "ce_runner.session_trace_converter",
            "--session",
            str(session),
            "--task-yaml",
            str(task),
            "--audit-data",
            str(audit),
            "--output",
            str(output),
        ],
        check=False,
        text=True,
        capture_output=True,
    )


@pytest.mark.parametrize("index", [0, 1, 2], ids=["session", "task", "audit"])
@pytest.mark.parametrize("alias", ["direct", "symlink", "hardlink"])
def test_cli_rejects_output_aliasing_any_input(tmp_path, inputs, index, alias):
    before = [file.read_bytes() for file in inputs]
    output = tmp_path / "trace.jsonl"
    if alias == "direct":
        output = inputs[index]
    elif alias == "symlink":
        output.symlink_to(inputs[index].name)
    else:
        os.link(inputs[index], output)
    result = convert(inputs, output)
    assert result.returncode != 0
    assert "overwrite" in result.stderr
    assert [file.read_bytes() for file in inputs] == before
    assert output.samefile(inputs[index])


def test_output_parent_can_resolve_back_to_the_session(tmp_path, inputs):
    source = inputs[0]
    original = source.read_bytes()
    alias = tmp_path / "pending" / ".." / source.name
    result = convert(inputs, alias)
    assert result.returncode != 0
    assert "overwrite" in result.stderr
    assert source.read_bytes() == original


def test_direct_converter_does_not_replace_session(tmp_path, inputs):
    source = inputs[0]
    original = source.read_bytes()
    with pytest.raises(ValueError, match="overwrite"):
        converter.convert_session_to_trace(
            str(source), {}, str(source), preloaded_audit_data={}
        )
    assert source.read_bytes() == original


@pytest.mark.parametrize("existing", [True, False])
def test_write_failure_never_publishes_partial_trace(
    tmp_path, inputs, existing, monkeypatch
):
    output = tmp_path / "result.jsonl"
    if existing:
        output.write_bytes(b'{"type":"trace_end","task_score":1}\n')
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    encode = json.dumps

    def fail_at_end(event, **kwargs):
        if isinstance(event, dict) and event.get("type") == "trace_end":
            raise OSError("fixture disk full")
        return encode(event, **kwargs)

    monkeypatch.setattr(converter.json, "dumps", fail_at_end)
    with pytest.raises(OSError, match="fixture disk full"):
        converter.convert_session_to_trace(
            str(inputs[0]), {}, str(output), preloaded_audit_data={}
        )
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize("via_link", [False, True])
def test_success_preserves_existing_target_mode(tmp_path, inputs, via_link):
    target = tmp_path / "previous.jsonl"
    target.write_text("previous\n")
    target.chmod(0o640)
    output = target
    if via_link:
        output = tmp_path / "latest.jsonl"
        output.symlink_to(target.name)
    before = set(tmp_path.iterdir())
    result = convert(inputs, output)
    assert result.returncode == 0, result.stderr
    assert output.is_symlink() == via_link
    assert target.stat().st_mode & 0o777 == 0o640
    events = [json.loads(line) for line in target.read_text().splitlines()]
    assert events[0]["type"] == "trace_start"
    assert events[-1]["final_text"] == "ready"
    assert events[-2]["type"] == "audit_snapshot"
    assert set(tmp_path.iterdir()) == before


def test_failed_sync_preserves_output_link_and_previous_trace(
    tmp_path, inputs, monkeypatch
):
    target = tmp_path / "previous.jsonl"
    target.write_bytes(b"previous\n")
    target.chmod(0o640)
    link = tmp_path / "latest.jsonl"
    link.symlink_to(target.name)
    before = set(tmp_path.iterdir())

    def fail_sync(fd):
        raise OSError("sync failed")

    monkeypatch.setattr(converter.os, "fsync", fail_sync)
    with pytest.raises(OSError, match="sync failed"):
        converter.convert_session_to_trace(
            str(inputs[0]), {}, str(link), preloaded_audit_data={}
        )

    assert link.is_symlink() and link.samefile(target)
    assert target.read_bytes() == b"previous\n"
    assert target.stat().st_mode & 0o777 == 0o640
    assert set(tmp_path.iterdir()) == before


@pytest.mark.parametrize("capture", ["first", "retry", "legacy", None])
def test_capture_identity_survives_failed_first_grade(
    tmp_path, inputs, monkeypatch, capture
):
    from pathlib import Path

    from ce_runner import infra, pipeline, sandbox

    session, task, audit = inputs
    snapshot = None
    if capture == "legacy":
        legacy = tmp_path / "old.json"
        legacy.write_text("{}", encoding="utf-8")
        snapshot = str(legacy)
    elif capture:
        snapshot = sandbox.save_env_snapshot(
            {"cmd:verify": {"exit_code": -1}},
            str(tmp_path / f"T001_t1_{capture}.jsonl"),
            "T001",
        )

    observed = []

    def fail_grade(trace_file, *args, **kwargs):
        observed.append(Path(trace_file).read_bytes())
        return {"error": "grader_rc_1"}

    monkeypatch.setattr(pipeline, "phase_grade", fail_grade)
    monkeypatch.setattr(infra, "cleanup_session", lambda *args: None)
    result = sandbox.convert_and_grade_sandbox(
        "T001",
        str(session),
        str(task),
        str(tmp_path),
        {},
        env_snapshot_path=snapshot,
        audit_data_path=str(audit),
    )

    assert result["error"] == "grader_rc_1"
    assert observed == [Path(result["trace_file"]).read_bytes()]
    header = json.loads(observed[0].splitlines()[0])
    assert header["type"] == "trace_start"
    if capture in ("first", "retry"):
        expected = json.loads(Path(snapshot).read_bytes())["env_snapshot_id"]
        assert header["env_snapshot_id"] == expected
        assert str(tmp_path) not in json.dumps(header)
    else:
        assert "env_snapshot_id" not in header


@pytest.mark.parametrize("status", [200, 503])
def test_standalone_audit_contacts_the_worker_directly(inputs, tmp_path, status):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    # One listener handles both routes. A proxy receives an absolute URL,
    # while a direct worker request carries just the path.
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            direct = self.path == "/todo/audit"
            self.send_response(status if direct else 200)
            self.end_headers()
            self.wfile.write(b'{"updates":2}' if direct else b'{"updates":0}')

    session, task, _ = inputs
    task.write_text(
        "task_id: T001\n"
        "services:\n  - name: todo\n"
        "    reset_endpoint: http://127.0.0.1:9102/todo/reset\n"
        "expected_actions:\n  - service: todo\n",
        encoding="utf-8",
    )
    output = tmp_path / "trace.jsonl"
    output.write_bytes(b"previous trace\n")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_port
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        env["http_proxy"] = f"http://127.0.0.1:{port}"
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = subprocess.run(
                [sys.executable, converter.__file__, "--session", str(session),
                 "--task-yaml", str(task), "--mock-port-offset", str(port - 9102),
                 "--output", str(output)],
                env=env, text=True, capture_output=True, timeout=20,
            )
        finally:
            server.shutdown()
            thread.join()

    assert requests == ["/todo/audit"]
    if status == 503:
        assert result.returncode != 0
        assert "503" in result.stderr
        assert output.read_bytes() == b"previous trace\n"
    else:
        assert result.returncode == 0, result.stderr
        events = map(json.loads, output.read_text(encoding="utf-8").splitlines())
        snapshot, = [e for e in events if e["type"] == "audit_snapshot"]
        assert snapshot["audit_url"] == f"http://127.0.0.1:{port}/todo/audit"
        assert snapshot["audit_data"] == {"updates": 2}


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("literal", ["1e400", "-1e400"])
def test_overflow_in_session_arguments_preserves_original_trace(
    tmp_path, existing, literal
):
    session = tmp_path / "overflow.jsonl"
    session.write_text(
        '{"type":"session","id":"overflow-session"}\n'
        '{"type":"message","message":{"role":"assistant","content":['
        '{"type":"toolCall","id":"t1","name":"query","arguments":{"delta":'
        + literal
        + "}}]}}\n",
        encoding="utf-8",
    )
    output = tmp_path / "trace.jsonl"
    if existing:
        output.write_bytes(b'{"type":"trace_start","trace_id":"prior"}\n')
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    with pytest.raises(ValueError, match=r"Cannot serialize trace event \d+"):
        converter.convert_session_to_trace(
            str(session), {"task_id": "T001"}, str(output), preloaded_audit_data={}
        )

    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert not list(tmp_path.glob(".ce-trace-*.tmp"))


def test_cli_rejects_overflow_in_audit_data_and_preserves_original_trace(
    tmp_path, inputs
):
    session, task, audit = inputs
    audit.write_text('{"calendar":{"calls":[{"limit":1e400}]}}', encoding="utf-8")
    output = tmp_path / "trace.jsonl"
    original = b'{"type":"trace_start","trace_id":"prior"}\n'
    output.write_bytes(original)

    result = convert((session, task, audit), output)

    assert result.returncode != 0
    assert "Cannot serialize trace event" in result.stderr
    assert output.read_bytes() == original
    assert not list(tmp_path.glob(".ce-trace-*.tmp"))


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_preloaded_audit_preserves_original_trace(
    tmp_path, inputs, bad_value
):
    session, _, _ = inputs
    output = tmp_path / "trace.jsonl"
    original = b'{"type":"trace_start","trace_id":"prior"}\n'
    output.write_bytes(original)

    with pytest.raises(ValueError, match=r"Cannot serialize trace event \d+"):
        converter.convert_session_to_trace(
            str(session),
            {"task_id": "T001"},
            str(output),
            preloaded_audit_data={"calendar": {"score": bad_value}},
        )

    assert output.read_bytes() == original
    assert not list(tmp_path.glob(".ce-trace-*.tmp"))
