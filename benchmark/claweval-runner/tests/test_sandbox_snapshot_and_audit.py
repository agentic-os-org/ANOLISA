"""Regression tests for sandbox local_grader_files and audit pre-fetch."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest


def _run_sandbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cli_error: str = "",
    audit_status: int = 200,
    required: bool | None = None,
    session: Path | None = None,
    interrupt_stop: bool = False,
    via_cli: bool = False,
) -> tuple[dict, list[str]]:
    from ce_runner import infra as infra_mod
    from ce_runner import sandbox as sandbox_mod
    from ce_runner import session_trace_converter as conv_mod

    task_dir = tmp_path / "task"
    (task_dir / "fixtures").mkdir(parents=True)
    (task_dir / "fixtures" / "expected.json").write_bytes(b'{"answer": 42}')
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text(
        "task_id: T_SANDBOX\nservices:\n  - name: calendar\n"
        "    reset_endpoint: http://localhost:9101/calendar/reset\n",
        encoding="utf-8",
    )
    if required is not None:
        with task_yaml.open("a", encoding="utf-8") as f:
            f.write(
                "expected_actions:\n  - service: calendar\n    action_key: created_events\n"
                f"    required: {required}\n"
            )
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir(exist_ok=True)

    events: list[str] = []

    task_def = SimpleNamespace(
        task_id="T_SANDBOX",
        sandbox_files=[],
        sandbox_grader_files=[],
        local_grader_files=["fixtures/expected.json"],
    )

    class FakeSandboxRunner:
        def __init__(self, _cfg):
            pass

        def start_container(self, run_id: str):
            events.append("start_container")
            return SimpleNamespace(sandbox_url="http://127.0.0.1:9999", run_id=run_id)

        def inject_files(self, _handle, _task_def, task_dir: str = ""):
            return 0

        def inject_grader_files(self, _handle, _task_def, task_dir: str = ""):
            return 0

        def stop_container(self, _handle):
            events.append("stop_container")
            if interrupt_stop:
                raise KeyboardInterrupt("stopping container")

    # Stub optional claw_eval modules imported lazily inside execute_task_sandbox
    for mod_name in (
        "claw_eval",
        "claw_eval.config",
        "claw_eval.models",
        "claw_eval.models.task",
        "claw_eval.runner",
        "claw_eval.runner.sandbox_runner",
    ):
        monkeypatch.setitem(sys.modules, mod_name, ModuleType(mod_name))
    sys.modules["claw_eval.config"].SandboxConfig = lambda image: SimpleNamespace(image=image)
    sys.modules["claw_eval.models.task"].TaskDefinition = SimpleNamespace(
        from_yaml=lambda _path: task_def
    )
    sys.modules["claw_eval.runner.sandbox_runner"].SandboxRunner = FakeSandboxRunner

    monkeypatch.setattr(infra_mod, "kill_mcp_bridges", lambda *_a: None)
    if session is None:
        monkeypatch.setattr(infra_mod, "configure_tools", lambda *_a, **_kw: ("agent1", None, None))
    else:
        from ce_runner.tool_injector import ToolInjectionContext, ToolInjector

        config = tmp_path / "openclaw.json"
        ctx = ToolInjectionContext("T_SANDBOX", "claweval-t_sandbox")
        config.write_text(json.dumps({"agents": {"list": [{"id": ctx.agent_id}]}}), encoding="utf-8")
        monkeypatch.setenv("OPENCLAW_CONFIG", str(config))
        monkeypatch.setattr(
            infra_mod, "configure_tools",
            lambda *_a, **_kw: (ctx.agent_id, ToolInjector(config), ctx),
        )
    monkeypatch.setattr(infra_mod, "cleanup_mock_services", lambda: events.append("cleanup_mock_services"))
    monkeypatch.setattr(infra_mod, "reset_services", lambda *_a, **_kw: None)
    monkeypatch.setattr(infra_mod, "start_mock_services", lambda *_a, **_kw: events.append("start_mock_services"))
    monkeypatch.setattr(infra_mod, "restart_gateway", lambda *_a, **_kw: True)
    from ce_runner import agent as agent_mod

    def run_cli(*_args, **_kwargs):
        monkeypatch.setattr(agent_mod._tls, "reason", cli_error, raising=False)
        return "" if cli_error else str(session or tmp_path / "session.jsonl")

    monkeypatch.setattr(sandbox_mod, "run_agent", run_cli)
    monkeypatch.setattr(sandbox_mod, "collect_env_snapshot", lambda *_a, **_kw: {})

    def get_audit(url, **kwargs):
        later = "stop_container" in events
        events.append("fetch_audit_data")
        return httpx.Response(
            200 if later else audit_status,
            request=httpx.Request("GET", url),
            json={"calls": [{"method": "later" if later else "POST"}]},
        )

    monkeypatch.setattr(conv_mod.httpx, "get", get_audit)
    if via_cli:
        from ce_runner import run_task

        monkeypatch.setattr(run_task, "check_gateway", lambda *_: 18789)
        monkeypatch.setattr(run_task, "make_trace_dir", lambda *_: str(trace_dir))
        monkeypatch.setattr(run_task, "require_valid_config", lambda *_: None)
        monkeypatch.setattr(run_task, "kill_mcp_bridges", lambda *_: None)
        monkeypatch.setattr(run_task, "cleanup_mock_services", lambda: None)
        monkeypatch.setattr(run_task, "convert_and_grade_sandbox", lambda *a, **kw: pytest.fail("graded"))
        run_task.run_single(SimpleNamespace(task=str(task_yaml), timeout=30, config=None, trace_prefix="test"))
        pytest.fail("expected sandbox failure")

    res = sandbox_mod.execute_task_sandbox(
        str(task_yaml), str(task_dir), str(trace_dir), model_config={}
    )
    return res, events


def test_failed_cli_skips_audit(tmp_path, monkeypatch):
    cli_error = "cli_exit_17: gateway unavailable"
    res, events = _run_sandbox(tmp_path, monkeypatch, cli_error=cli_error)

    assert res == {"task_id": "T_SANDBOX", "error": cli_error}
    assert events[-2:] == ["cleanup_mock_services", "stop_container"]
    assert "fetch_audit_data" not in events
    assert list((tmp_path / "traces").iterdir()) == []


@pytest.mark.parametrize("audit_status", [200, 503])
def test_single_task_converts_only_its_own_audit(tmp_path, monkeypatch, audit_status):
    from ce_runner import session_trace_converter as converter

    res, events = _run_sandbox(tmp_path, monkeypatch, audit_status=audit_status)
    assert "error" not in res

    # 1. local_grader_files persisted even though collect_env_snapshot returned {}
    snap_path = res["env_snapshot_path"]
    assert snap_path and Path(snap_path).is_file()
    saved_snap = json.loads(Path(snap_path).read_text(encoding="utf-8"))
    entry = saved_snap["local_file:fixtures/expected.json"]
    assert entry["encoding"] == "base64"
    assert base64.b64decode(entry["content"]) == b'{"answer": 42}'

    # 2. audit data pre-fetched after start_mock_services and BEFORE teardown cleanup
    assert events == [
        "start_container",
        "cleanup_mock_services",
        "start_mock_services",
        "fetch_audit_data",
        "cleanup_mock_services",
        "stop_container",
    ]

    # The converter must never see a different trial after teardown.
    session = Path(res["session_file"])
    session.write_text(
        '{"type":"message","message":{"role":"assistant","content":"Done"}}\n',
        encoding="utf-8",
    )
    trace = tmp_path / "trace.jsonl"
    task = tmp_path / "task" / "task.yaml"
    argv = ["converter", "--session", str(session), "--task-yaml", str(task)]
    argv.extend(["--output", str(trace)])
    if res["audit_data_path"]:
        argv.extend(["--audit-data", res["audit_data_path"]])
    monkeypatch.setattr(sys, "argv", argv)
    converter.main()
    records = [
        json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()
    ]
    audits = {
        r["service_name"]: r["audit_data"]
        for r in records
        if r["type"] == "audit_snapshot"
    }
    expected = (
        {"calendar": {"calls": [{"method": "POST"}]}} if audit_status == 200 else {}
    )
    assert audits == expected
    assert events.count("fetch_audit_data") == 1
    assert (
        json.loads(Path(res["audit_data_path"]).read_text(encoding="utf-8")) == expected
    )


@pytest.mark.parametrize("required", [False, True])
def test_single_task_audit_failure_respects_expected_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, required: bool
) -> None:
    (tmp_path / "session.jsonl").write_text("original answer\n", encoding="utf-8")
    res, events = _run_sandbox(
        tmp_path, monkeypatch, audit_status=503, required=required
    )
    assert events.count("fetch_audit_data") == 1
    assert events[-2:] == ["cleanup_mock_services", "stop_container"]
    if required:
        assert "calendar" in res["error"] and "503" in res["error"]
        (saved,) = (tmp_path / "traces" / "sessions").glob("*.session.jsonl")
        assert saved.read_text(encoding="utf-8") == "original answer\n"
    else:
        assert "error" not in res
        snapshot = Path(res["audit_data_path"]).read_text(encoding="utf-8")
        assert json.loads(snapshot) == {}


@pytest.mark.parametrize("failure", ["snapshot", "audit", "archive", "interrupt", "stop", "none"])
def test_completed_session_survives_sandbox_cleanup(tmp_path, monkeypatch, failure):
    from ce_runner import sandbox

    session = tmp_path / "agents" / "claweval-t_sandbox" / "sessions" / "answer.jsonl"
    session.parent.mkdir(parents=True)
    answer = '{"answer":"完成"}\n'.encode()
    session.write_bytes(answer)
    traces = tmp_path / "traces"
    traces.mkdir()
    if failure in ("audit", "archive"):
        (traces / "audit_snapshots").touch()
    if failure == "archive":
        (traces / "sessions").touch()
    if failure in ("snapshot", "interrupt"):
        def fail_save(*args):
            if failure == "interrupt":
                raise KeyboardInterrupt("saving snapshot")
            raise OSError("snapshot unavailable")

        monkeypatch.setattr(sandbox, "save_env_snapshot", fail_save)

    if failure in ("interrupt", "stop"):
        with pytest.raises(KeyboardInterrupt, match="saving snapshot|stopping container"):
            _run_sandbox(tmp_path, monkeypatch, session=session, interrupt_stop=failure == "stop")
    else:
        result, events = _run_sandbox(tmp_path, monkeypatch, session=session)
        assert events[-2:] == ["cleanup_mock_services", "stop_container"]
        if failure == "none":
            assert result["session_file"] == str(session)
            assert session.read_bytes() == answer
            assert not (traces / "sessions").exists()
            return
        assert ("snapshot unavailable" if failure == "snapshot" else "audit_snapshots") in result["error"]

    config = json.loads((tmp_path / "openclaw.json").read_text(encoding="utf-8"))
    assert config["agents"]["list"] == []
    if failure == "archive":
        assert session.read_bytes() == answer
        assert (traces / "sessions").is_file()
    else:
        (saved,) = (traces / "sessions").glob("*.session.jsonl")
        assert saved.read_bytes() == answer
        assert not session.exists()


@pytest.mark.parametrize("interrupt", [False, True])
def test_outer_cleanup_protects_session_after_failed_config_write(tmp_path, monkeypatch, interrupt):
    import atexit
    from ce_runner import tool_injector

    session = tmp_path / "agents" / "claweval-t_sandbox" / "sessions" / "answer.jsonl"
    session.parent.mkdir(parents=True)
    session.write_bytes(b'{"answer":42}\n')
    traces = tmp_path / "traces"
    traces.mkdir()
    (traces / "sessions").touch()
    if not interrupt:
        (traces / "audit_snapshots").touch()

    def fail_write(*args):
        raise OSError("cannot unregister agent")

    # The outer cleanup uses infra.atomic_write_config and can retry.
    monkeypatch.setattr(tool_injector, "atomic_write_config", fail_write)
    hooks = []
    monkeypatch.setattr(atexit, "register", hooks.append)
    monkeypatch.setattr(atexit, "unregister", hooks.remove)
    with pytest.raises(KeyboardInterrupt if interrupt else SystemExit) as caught:
        _run_sandbox(tmp_path, monkeypatch, session=session, via_cli=True, interrupt_stop=interrupt)
    if interrupt:
        (emergency_cleanup,) = hooks
        emergency_cleanup()
    else:
        assert caught.value.code == 1
        assert not hooks
    config = json.loads((tmp_path / "openclaw.json").read_text(encoding="utf-8"))
    assert config["agents"]["list"] == []
    assert session.read_bytes() == b'{"answer":42}\n'


def test_unwritable_audit_snapshot_stops_before_conversion(tmp_path, monkeypatch):
    blocked = tmp_path / "traces" / "audit_snapshots"
    blocked.parent.mkdir()
    blocked.write_text("occupied", encoding="utf-8")

    res, events = _run_sandbox(tmp_path, monkeypatch)

    assert "audit_snapshots" in res.get("error", "")
    assert events[-2:] == ["cleanup_mock_services", "stop_container"]


def test_audit_capture_exception_cannot_enable_live_fetch(tmp_path, monkeypatch):
    from ce_runner import session_trace_converter as converter

    def fail_capture(_task):
        raise RuntimeError()

    monkeypatch.setattr(converter, "fetch_audit_data", fail_capture)
    res, events = _run_sandbox(tmp_path, monkeypatch)

    assert res.get("error") == "RuntimeError"
    assert events[-2:] == ["cleanup_mock_services", "stop_container"]


def test_attach_local_grader_files_before_save_writes_nonempty_snapshot(tmp_path: Path) -> None:
    """Shared helper used by both sandbox.py and batch_runner.py works on empty snapshot."""
    from ce_runner.sandbox import attach_local_grader_files, save_env_snapshot

    (tmp_path / "ref.txt").write_bytes(b"ground-truth")
    snap: dict = {}
    task_def = SimpleNamespace(local_grader_files=["ref.txt", "missing.txt"])
    attach_local_grader_files(snap, task_def, str(tmp_path))

    out_json = save_env_snapshot(snap, str(tmp_path / "t1.jsonl"), "T1")
    assert out_json and Path(out_json).is_file()
    data = json.loads(Path(out_json).read_text(encoding="utf-8"))
    assert "local_file:ref.txt" in data
    assert "local_file:missing.txt" not in data
    assert base64.b64decode(data["local_file:ref.txt"]["content"]) == b"ground-truth"
