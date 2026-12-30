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

"""Offline regression tests for sandbox snapshot capture, trace preservation, and startup cleanup."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest

from ce_runner import infra, pipeline, sandbox


def _write_trace(path: Path, trace_id: str = "trace-u1") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"type": "trace_start", "trace_id": trace_id, "task_id": "T001"})
        + "\n"
        + json.dumps({"type": "trace_end", "input_tokens": 12, "output_tokens": 8})
        + "\n",
        encoding="utf-8",
    )


def _install_fake_claw_eval(
    monkeypatch: pytest.MonkeyPatch,
    runner_cls: type,
    task_id: str = "T_START",
) -> None:
    task_def = SimpleNamespace(
        task_id=task_id,
        sandbox_files=[],
        sandbox_grader_files=[],
        local_grader_files=[],
    )
    for mod_name in (
        "claw_eval",
        "claw_eval.config",
        "claw_eval.models",
        "claw_eval.models.task",
        "claw_eval.runner",
        "claw_eval.runner.sandbox_runner",
    ):
        monkeypatch.setitem(sys.modules, mod_name, ModuleType(mod_name))
    sys.modules["claw_eval.config"].SandboxConfig = lambda image: SimpleNamespace(
        image=image
    )
    sys.modules["claw_eval.models.task"].TaskDefinition = SimpleNamespace(
        from_yaml=lambda _path: task_def
    )
    sys.modules["claw_eval.runner.sandbox_runner"].SandboxRunner = runner_cls


# ── convert_and_grade_sandbox trace preservation & path validation ────────────


def test_convert_and_grade_preserves_trace_file_when_phase_grade_raises(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = tmp_path / "raw_session.jsonl"
    session.write_text('{"type":"session","version":3}\n', encoding="utf-8")
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()

    converted_paths: list[Path] = []

    def fake_convert(source: str, task: str, target: str, **kwargs: object) -> bool:
        out = Path(target)
        _write_trace(out, trace_id="trace-kept")
        converted_paths.append(out)
        return True

    def fake_cleanup(session_path: str, _session_id: str) -> None:
        Path(session_path).unlink(missing_ok=True)

    def crashing_grade(*_args: object, **_kwargs: object) -> dict:
        raise RuntimeError("judge backend 503")

    monkeypatch.setattr(pipeline, "phase_convert", fake_convert)
    monkeypatch.setattr(pipeline, "phase_grade", crashing_grade)
    monkeypatch.setattr(infra, "cleanup_session", fake_cleanup)

    result = sandbox.convert_and_grade_sandbox(
        "T001", str(session), str(task_yaml), str(trace_dir), {}
    )

    assert len(converted_paths) == 1
    assert not session.exists()
    assert result["error"] == "judge backend 503"
    assert result["trace_file"] == str(converted_paths[0])
    assert Path(result["trace_file"]).is_file()
    assert result["session_archive_file"]
    assert Path(result["session_archive_file"]).is_file()


def test_convert_and_grade_preserves_trace_across_scores_and_cleanup_error_only_if_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()

    # 1. Scores dict with trace_file=None must not clobber the converted trace link.
    session_1 = tmp_path / "s1.jsonl"
    session_1.write_text('{"type":"session"}\n', encoding="utf-8")
    monkeypatch.setattr(
        pipeline,
        "phase_convert",
        lambda _s, _t, target, **_kw: _write_trace(Path(target), "t1") or True,
    )
    monkeypatch.setattr(infra, "cleanup_session", lambda *_a: None)
    monkeypatch.setattr(
        pipeline,
        "phase_grade",
        lambda *_a, **_kw: {
            "passed": False,
            "task_score": 0.0,
            "error": "grader_rc_1",
            "trace_file": None,
        },
    )
    res_scores = sandbox.convert_and_grade_sandbox(
        "T001", str(session_1), str(task_yaml), str(trace_dir), {}
    )
    assert res_scores["error"] == "grader_rc_1"
    assert res_scores["trace_file"] is not None
    assert Path(res_scores["trace_file"]).is_file()

    # 2. Cleanup failure after conversion still preserves trace_file.
    monkeypatch.setattr(
        infra,
        "cleanup_session",
        lambda *_a: (_ for _ in ()).throw(OSError("session busy")),
    )
    res_cleanup = sandbox.convert_and_grade_sandbox(
        "T001", str(session_1), str(task_yaml), str(trace_dir), {}
    )
    assert res_cleanup["error"] == "session busy"
    assert res_cleanup["trace_file"] is not None
    assert Path(res_cleanup["trace_file"]).is_file()

    # 3. If a competing process replaces the trace file before phase_grade raises,
    #    the foreign file must NOT be linked back to this trial.
    monkeypatch.setattr(infra, "cleanup_session", lambda *_a: None)

    def tamper_then_raise(trace_file: str, *_args: object, **_kwargs: object) -> dict:
        p = Path(trace_file)
        replacement = p.with_suffix(".replaced")
        _write_trace(replacement, trace_id="foreign-trace")
        replacement.replace(p)
        raise RuntimeError("grader lost race")

    monkeypatch.setattr(pipeline, "phase_grade", tamper_then_raise)
    res_tampered = sandbox.convert_and_grade_sandbox(
        "T001", str(session_1), str(task_yaml), str(trace_dir), {}
    )
    assert res_tampered["error"] == "grader lost race"
    assert res_tampered["trace_file"] is None


def test_convert_and_grade_validates_paths_before_conversion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = tmp_path / "session.jsonl"
    session.write_text('{"type":"session"}\n', encoding="utf-8")
    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T001\n", encoding="utf-8")
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()
    blocker = tmp_path / "not_a_dir.txt"
    blocker.write_text("x", encoding="utf-8")

    convert_called: list[bool] = []
    monkeypatch.setattr(
        pipeline,
        "phase_convert",
        lambda *_a, **_kw: convert_called.append(True) or True,
    )

    bad_cases = [
        (str(session), str(task_yaml), "", None, None),
        (str(session), str(task_yaml), str(blocker), None, None),
        ("bad\x00session.jsonl", str(task_yaml), str(trace_dir), None, None),
        (str(session), "   ", str(trace_dir), None, None),
        (str(session), str(task_yaml), str(trace_dir), "bad\nsnap.json", None),
        (str(session), str(task_yaml), str(trace_dir), None, "   "),
    ]
    for s_path, t_path, tr_dir, snap_path, audit_path in bad_cases:
        with pytest.raises(ValueError):
            sandbox.convert_and_grade_sandbox(
                "T001",
                s_path,
                t_path,
                tr_dir,
                {},
                env_snapshot_path=snap_path,
                audit_data_path=audit_path,
            )

    assert convert_called == []


# ── collect_env_snapshot URL normalization, validation, and /glob errors ─────


@pytest.mark.parametrize(
    "raw_url",
    [
        "http://localhost:32778/",
        "http://localhost:32778///",
        "  http://localhost:32778/  ",
    ],
)
def test_collect_env_snapshot_strips_trailing_slash_on_all_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    raw_url: str,
) -> None:
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        assert not request.url.path.startswith("//"), f"double slash URL: {request.url}"
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path == "/exec":
            return httpx.Response(200, json={"exit_code": 0, "stdout": body["command"]})
        if request.url.path == "/glob":
            return httpx.Response(200, json={"files": [{"path": "/work/a.png"}]})
        if request.url.path == "/read":
            return httpx.Response(
                200,
                json={"frames": [{"image_b64": base64.b64encode(b"IMG").decode()}]},
            )
        return httpx.Response(404, json={"error": "not found"})

    real_client = httpx.Client
    monkeypatch.setattr(
        sandbox.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    snap = sandbox.collect_env_snapshot(
        raw_url,
        {
            "env_snapshot_commands": ["echo ok"],
            "env_snapshot_files": ["/work/*.png", "/work/direct.png"],
            "sandbox_grader_files": ["fixtures/ref.png"],
        },
    )

    assert seen_paths == ["/exec", "/glob", "/read", "/read", "/read"]
    assert snap["cmd:echo ok"] == {"exit_code": 0, "stdout": "echo ok"}
    assert snap["file:/work/a.png"]["encoding"] == "base64"
    assert snap["file:/work/direct.png"]["encoding"] == "base64"
    assert snap["file:/workspace/fixtures/ref.png"]["encoding"] == "base64"


@pytest.mark.parametrize(
    ("payload", "expected_fragment"),
    [
        ({"error": "permission denied", "files": []}, "permission denied"),
        (
            {"status": "error", "message": "invalid glob syntax", "files": []},
            "invalid glob syntax",
        ),
        ({"status": "error", "detail": "root inaccessible"}, "root inaccessible"),
        ({"status": "ERROR", "files": []}, "error status"),
        ({"error": {"code": 13}, "files": []}, "13"),
    ],
)
def test_collect_env_snapshot_records_http200_glob_error_as_capture_failed(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict,
    expected_fragment: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/glob"
        return httpx.Response(200, json=payload)

    real_client = httpx.Client
    monkeypatch.setattr(
        sandbox.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    snap = sandbox.collect_env_snapshot(
        "http://sandbox.local/",
        {"env_snapshot_files": ["/secret/*.png"]},
    )

    entry = snap["file:/secret/*.png"]
    assert entry["capture_failed"] is True
    assert expected_fragment in entry["error"]


def test_collect_env_snapshot_validates_sandbox_url_and_command_file_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests_seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        requests_seen.append((request.url.path, body))
        if request.url.path == "/exec":
            return httpx.Response(200, json={"exit_code": 0, "stdout": "ok"})
        if request.url.path == "/read":
            return httpx.Response(200, json={"encoding": "utf-8", "content": "hi"})
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(
        sandbox.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    for bad_url in ("", "   ", "/", "http://sandbox.local\n", 12345):
        with pytest.raises(ValueError):
            sandbox.collect_env_snapshot(bad_url, {})  # type: ignore[arg-type]

    snap = sandbox.collect_env_snapshot(
        "http://sandbox.local/",
        {
            "env_snapshot_commands": [None, "", "   ", 123, "bad\x00cmd", "echo ok"],
            "env_snapshot_files": [None, "", "   ", 456, "bad\npath.txt", "/ok.txt"],
        },
    )

    assert requests_seen == [
        ("/exec", {"command": "echo ok", "timeout_seconds": 10.0}),
        ("/read", {"path": "/ok.txt"}),
    ]
    assert snap["cmd:echo ok"] == {"exit_code": 0, "stdout": "ok"}
    assert snap["file:/ok.txt"] == {"encoding": "utf-8", "content": "hi"}
    for bad_cmd in (None, "", "   ", 123, "bad\x00cmd"):
        assert "error" in snap[f"cmd:{bad_cmd}"]
    for bad_pat in (None, "", "   ", 456, "bad\npath.txt"):
        assert snap[f"file:{bad_pat}"]["capture_failed"] is True


# ── execute_task_sandbox start_container failure & runner resource cleanup ───


@pytest.mark.parametrize("error_cls", [RuntimeError, KeyboardInterrupt])
@pytest.mark.parametrize("close_mode", ["method", "client", "close_raises", "stub"])
def test_execute_task_sandbox_closes_runner_resources_on_start_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_cls: type[BaseException],
    close_mode: str,
) -> None:
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text("task_id: T_START\n", encoding="utf-8")
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()

    events: list[str] = []

    class FakeRunner:
        def __init__(self, _cfg: object) -> None:
            if close_mode == "client":
                self._client = SimpleNamespace(
                    close=lambda: events.append("client.close")
                )
            elif close_mode == "stub":
                self.close = "not-callable"

        def start_container(self, run_id: str) -> object:
            events.append("start_container")
            raise error_cls("docker daemon unreachable")

    if close_mode == "method":
        FakeRunner.close = lambda self: events.append("runner.close")
    elif close_mode == "close_raises":

        def broken_close(self: object) -> None:
            events.append("runner.close")
            raise OSError("socket already closed")

        FakeRunner.close = broken_close

    _install_fake_claw_eval(monkeypatch, FakeRunner, task_id="T_START")

    if error_cls is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt, match="docker daemon unreachable"):
            sandbox.execute_task_sandbox(
                str(task_yaml), str(task_dir), str(trace_dir), model_config={}
            )
    else:
        result = sandbox.execute_task_sandbox(
            str(task_yaml), str(task_dir), str(trace_dir), model_config={}
        )
        assert result == {"task_id": "T_START", "error": "docker daemon unreachable"}

    expected_events = ["start_container"]
    if close_mode in ("method", "close_raises"):
        expected_events.append("runner.close")
    elif close_mode == "client":
        expected_events.append("client.close")
    assert events == expected_events


def test_execute_task_sandbox_closes_runner_after_stop_container_in_teardown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text("task_id: T_TEARDOWN_CLOSE\n", encoding="utf-8")
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()

    events: list[str] = []

    class ClosingRunner:
        def __init__(self, _cfg: object) -> None:
            pass

        def start_container(self, run_id: str) -> SimpleNamespace:
            events.append("start_container")
            return SimpleNamespace(sandbox_url="http://127.0.0.1:9999", run_id=run_id)

        def inject_files(self, *_a: object, **_kw: object) -> int:
            return 0

        def stop_container(self, _handle: object) -> bool:
            events.append("stop_container")
            return True

        def close(self) -> None:
            events.append("runner.close")

    _install_fake_claw_eval(monkeypatch, ClosingRunner, task_id="T_TEARDOWN_CLOSE")
    monkeypatch.setattr(infra, "configure_tools", lambda *_a, **_kw: ("agent", None, None))
    monkeypatch.setattr(infra, "cleanup_mock_services", lambda: 0)
    monkeypatch.setattr(infra, "start_mock_services", lambda *_a, **_kw: None)
    monkeypatch.setattr(infra, "reset_services", lambda *_a, **_kw: None)
    monkeypatch.setattr(infra, "kill_mcp_bridges", lambda *_a, **_kw: 0)
    monkeypatch.setattr(infra, "restart_gateway", lambda *_a, **_kw: False)

    result = sandbox.execute_task_sandbox(
        str(task_yaml), str(task_dir), str(trace_dir), model_config={}
    )
    assert result == {
        "task_id": "T_TEARDOWN_CLOSE",
        "error": "Gateway restart timed out",
    }
    assert events == ["start_container", "stop_container", "runner.close"]
