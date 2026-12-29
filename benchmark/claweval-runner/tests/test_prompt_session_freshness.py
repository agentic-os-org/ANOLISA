"""Successful prompt requests cannot reuse unchanged historical session files."""

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx
import pytest


@pytest.fixture
def prompt_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    common = ModuleType("ce_runner._common")
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps({"gateway": {"port": 1234, "auth": {"token": "offline"}}}),
        encoding="utf-8",
    )
    common.OPENCLAW_CONFIG = str(config)
    common._REPO_DIR = tmp_path
    common.load_task_yaml = lambda *args: {}
    warnings = []
    common.log = warnings.append
    sessions = tmp_path / "agent/sessions"
    sessions.mkdir(parents=True)
    common._agent_sessions_dir = lambda agent_id: str(sessions)
    infra = ModuleType("ce_runner.infra")
    for name in (
        "configure_tools",
        "cleanup_mock_services",
        "kill_mcp_bridges",
        "reset_services",
        "start_mock_services",
        "restart_gateway",
        "cleanup_config",
        "check_gateway",
    ):
        setattr(
            infra,
            name,
            lambda *args: pytest.fail("prompt helper must not set up infrastructure"),
        )
    package = ModuleType("ce_runner")
    package.__path__ = [str(Path(__file__).parents[1] / "src/ce_runner")]
    monkeypatch.setitem(sys.modules, "ce_runner", package)
    monkeypatch.setitem(sys.modules, "ce_runner._common", common)
    monkeypatch.setitem(sys.modules, "ce_runner.infra", infra)
    monkeypatch.setattr(sys, "path", list(sys.path))
    path = Path(__file__).parents[1] / "scripts/prompt_task.py"
    spec = importlib.util.spec_from_file_location("prompt_freshness_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls, actions = [], []

    def posted(*args, **kwargs):
        calls.append((args, kwargs))
        for action in actions:
            action()
        return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(httpx, "post", posted)
    return module, sessions, actions, calls, warnings


def test_unchanged_historical_file_is_not_a_request_result(prompt_session):
    module, sessions, _, _, warnings = prompt_session
    (sessions / "old.jsonl").write_text("old\n", encoding="utf-8")
    assert module._send_prompt("new prompt", "agent", 10) == ""
    assert any("session" in warning.lower() for warning in warnings)


def test_new_session_wins_over_future_dated_old_file(prompt_session):
    module, sessions, actions, calls, _ = prompt_session
    old, new = sessions / "old.jsonl", sessions / "new.jsonl"
    old.write_text("old\n", encoding="utf-8")
    os.utime(old, ns=(4_000_000_000_000_000_000, 4_000_000_000_000_000_000))
    actions.append(lambda: new.write_text("new\n", encoding="utf-8"))
    assert module._send_prompt("new prompt", "agent", 10) == str(new)
    assert calls[0][1]["json"]["model"] == "openclaw/agent"
    assert calls[0][1]["timeout"] == 130


def test_updated_existing_session_is_selected(prompt_session):
    module, sessions, actions, _, _ = prompt_session
    path = sessions / "existing.jsonl"
    path.write_text("old\n", encoding="utf-8")
    stamp = path.stat().st_mtime_ns

    def appended():
        with path.open("a", encoding="utf-8") as stream:
            stream.write("new\n")
        os.utime(path, ns=(stamp, stamp))

    actions.append(appended)
    assert module._send_prompt("prompt", "agent", 10) == str(path)


def test_trajectory_only_update_does_not_reuse_old_session(prompt_session):
    module, sessions, actions, _, _ = prompt_session
    (sessions / "old.jsonl").write_text("old\n", encoding="utf-8")
    actions.append(
        lambda: (sessions / "new.trajectory.jsonl").write_text(
            "new\n", encoding="utf-8"
        )
    )
    assert module._send_prompt("prompt", "agent", 10) == ""


def test_jsonl_directory_is_not_a_session_file(prompt_session):
    module, sessions, actions, _, _ = prompt_session
    actions.append(lambda: (sessions / "new.jsonl").mkdir())
    assert module._send_prompt("prompt", "agent", 10) == ""


def test_empty_session_directory_remains_no_result(prompt_session):
    module, _, _, _, _ = prompt_session
    assert module._send_prompt("prompt", "agent", 10) == ""


def test_failed_http_call_remains_no_result(prompt_session, monkeypatch):
    module, sessions, _, _, _ = prompt_session
    (sessions / "old.jsonl").write_text("old\n", encoding="utf-8")

    def failed(*args, **kwargs):
        raise httpx.ConnectError("offline failure")

    monkeypatch.setattr(httpx, "post", failed)
    assert module._send_prompt("prompt", "agent", 10) == ""


def test_unreadable_directory_cannot_certify_freshness_but_request_runs(
    prompt_session, monkeypatch
):
    module, sessions, _, calls, warnings = prompt_session
    original = Path.iterdir

    def entries(path):
        if path == sessions:
            raise PermissionError("cannot observe sessions")
        return original(path)

    monkeypatch.setattr(Path, "iterdir", entries)
    assert module._send_prompt("prompt", "agent", 10) == ""
    assert len(calls) == 1
    assert any("Cannot inspect sessions" in warning for warning in warnings)


def test_unknown_before_state_cannot_make_old_file_fresh(prompt_session, monkeypatch):
    module, sessions, _, _, _ = prompt_session
    path = sessions / "old.jsonl"
    path.write_text("old\n", encoding="utf-8")
    original = Path.stat
    failures = [True]

    def inspected(file, *args, **kwargs):
        if file == path and failures:
            failures.pop()
            raise PermissionError("cannot inspect old file")
        return original(file, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", inspected)
    assert module._send_prompt("prompt", "agent", 10) == ""


def test_equal_fresh_timestamps_have_deterministic_filename_order(prompt_session):
    module, sessions, actions, _, _ = prompt_session
    first, last = sessions / "a.jsonl", sessions / "z.jsonl"

    def created():
        for path in (first, last):
            path.write_text("new\n", encoding="utf-8")
            os.utime(path, ns=(2_000_000_000_000_000_000, 2_000_000_000_000_000_000))

    actions.append(created)
    assert module._send_prompt("prompt", "agent", 10) == str(last)


@pytest.mark.parametrize(
    ("tail", "expected"),
    [
        ([], ""),
        ([("assistant", " \t\n")], ""),
        ([("assistant", "  answer  "), ("assistant", "")], "  answer  "),
        (
            [
                ("assistant", "current answer"),
                ("assistant", [{"type": "text", "text": " \n"}]),
            ],
            "current answer",
        ),
        ([("assistant", [{"type": "toolCall"}]), ("toolResult", "done")], ""),
        (
            [
                ("assistant", [{"type": "toolCall"}]),
                ("toolResult", "done"),
                ("assistant", "current answer"),
            ],
            "current answer",
        ),
        ([("assistant", [{"type": "text", "text": "new reply"}])], "new reply"),
    ],
)
def test_reused_session_only_answers_the_latest_prompt(prompt_session, tail, expected):
    module, sessions, actions, _, _ = prompt_session
    path = sessions / "existing.jsonl"

    def append(messages):
        with path.open("a", encoding="utf-8") as stream:
            for role, content in messages:
                message = {"role": role, "content": content}
                print(json.dumps({"type": "message", "message": message}), file=stream)

    append([("user", "first"), ("assistant", "previous answer")])
    actions.append(lambda: append([("user", "second"), *tail]))

    selected = module._send_prompt("second", "agent", 10)
    assert selected == str(path)
    assert module._parse_assistant_response(selected) == expected


@pytest.mark.parametrize("reason", ["aborted", "error", "length", "toolUse"])
@pytest.mark.parametrize("recovered", [False, True])
def test_prompt_ignores_failed_replies(
    prompt_session: tuple, reason: str, recovered: bool
) -> None:
    module, sessions, actions, _, _ = prompt_session
    path = sessions / "requested.jsonl"

    def reply(text: str, stop: str) -> str:
        msg = {"role": "assistant", "content": text, "stopReason": stop}
        event = {"type": "message", "timestamp": "2026-07-03T12:00:00Z", "message": msg}
        return json.dumps(event) + "\n"

    rows = reply("Partial answer", reason)
    if recovered:
        rows += reply("Booked", "stop")
    actions.append(lambda: path.write_text(rows, encoding="utf-8"))
    session = module._send_prompt("Book a meeting", "agent", 10)
    assert session == str(path)
    expected = "Booked" if recovered else ""
    assert module._parse_assistant_response(session) == expected

    with path.open("a", encoding="utf-8") as stream:
        stream.write(reply(" \t", "stop"))
    assert module._parse_assistant_response(session) == expected


def test_send_prompt_bypasses_ambient_proxy_for_loopback_gateway(
    prompt_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, sessions, actions, calls, _ = prompt_session
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    fresh = sessions / "fresh.jsonl"
    actions.append(lambda: fresh.write_text("ok\n", encoding="utf-8"))

    assert module._send_prompt("ping", "agent", 15) == str(fresh)
    assert len(calls) == 1
    assert calls[0][1]["trust_env"] is False


def _stub_prompt_sandbox(monkeypatch: pytest.MonkeyPatch, runner: object) -> None:
    for mod_name, attrs in (
        ("claw_eval", {"__path__": []}),
        ("claw_eval.config", {"SandboxConfig": lambda image: SimpleNamespace(image=image)}),
        ("claw_eval.models", {"__path__": []}),
        (
            "claw_eval.models.task",
            {"TaskDefinition": SimpleNamespace(from_yaml=lambda _p: SimpleNamespace(sandbox_files=[]))},
        ),
        ("claw_eval.runner", {"__path__": []}),
        ("claw_eval.runner.sandbox_runner", {"SandboxRunner": lambda _c: runner}),
    ):
        stub = ModuleType(mod_name)
        stub.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, mod_name, stub)


def _wire_prompt_lifecycle(
    module: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    task_id: str,
    run_id: str,
    *,
    fail_reset: bool = False,
) -> tuple[Path, Path, list[tuple]]:
    task_dir = tmp_path / task_id
    task_dir.mkdir()
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text(f"task_id: {task_id}\n", encoding="utf-8")

    events: list[tuple] = []
    handle = SimpleNamespace(run_id=run_id, sandbox_url="http://127.0.0.1:19010")
    runner = SimpleNamespace(
        start_container=lambda run_id: handle,
        inject_files=lambda _h, _td, task_dir: 0,
        stop_container=lambda h: events.append(("stop_container", h.run_id)),
    )
    _stub_prompt_sandbox(monkeypatch, runner)
    monkeypatch.setattr(module, "load_task_yaml", lambda _p: {"task_id": task_id})
    monkeypatch.setattr(module, "check_gateway", lambda _cp: 18789)
    monkeypatch.setattr(
        module, "configure_tools",
        lambda *_a, **_kw: (f"claweval-{task_id.lower()}", None, SimpleNamespace(mcp_name="m")),
    )
    monkeypatch.setattr(module, "cleanup_mock_services", lambda: events.append(("cleanup_mock_services",)))
    monkeypatch.setattr(module, "start_mock_services", lambda ty, td: events.append(("start_mock_services", ty, td)))

    def _reset(ty: str, after_start: bool = False) -> None:
        events.append(("reset_services", ty, after_start))
        if fail_reset:
            raise RuntimeError("reset contacts failed")

    monkeypatch.setattr(module, "reset_services", _reset)
    if fail_reset:
        monkeypatch.setattr(module, "restart_gateway", lambda *_a, **_kw: pytest.fail("should not restart gateway"))
    else:
        monkeypatch.setattr(module, "restart_gateway", lambda _cp, _p: (events.append(("restart_gateway",)), True)[1])
        monkeypatch.setattr(module, "_send_prompt", lambda *_a, **_kw: (events.append(("send_prompt",)), "s.jsonl")[1])
        monkeypatch.setattr(module, "_parse_assistant_response", lambda _sf: "hello")
    monkeypatch.setattr(module, "kill_mcp_bridges", lambda ty: events.append(("kill_mcp_bridges", ty)))
    monkeypatch.setattr(module, "cleanup_config", lambda **_kw: events.append(("cleanup_config",)))
    monkeypatch.setattr(sys, "argv", ["prompt_task.py", str(task_yaml)])
    return task_dir, task_yaml, events


def test_main_resets_after_start_and_tears_down_mcp_bridges(
    prompt_session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _, _, _, _ = prompt_session
    task_dir, task_yaml, events = _wire_prompt_lifecycle(
        module, tmp_path, monkeypatch, "T001_prompt", "p-1"
    )
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 0

    start_idx = events.index(("start_mock_services", str(task_yaml), str(task_dir)))
    reset_idx = events.index(("reset_services", str(task_yaml), True))
    restart_idx = events.index(("restart_gateway",))
    kill_idx = events.index(("kill_mcp_bridges", str(task_yaml)))
    cfg_idx = events.index(("cleanup_config",))
    assert events.index(("cleanup_mock_services",)) < start_idx < reset_idx < restart_idx
    assert events.index(("stop_container", "p-1")) < kill_idx < cfg_idx
    assert events.count(("cleanup_mock_services",)) == 2


def test_main_aborts_on_post_start_reset_failure_and_skips_mock_cleanup_before_phase4(
    prompt_session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module, _, _, _, _ = prompt_session
    _, task_yaml, events = _wire_prompt_lifecycle(
        module, tmp_path, monkeypatch, "T002_prompt_fail", "p-2", fail_reset=True
    )
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 1
    assert ("reset_services", str(task_yaml), True) in events
    assert ("stop_container", "p-2") in events
    assert ("kill_mcp_bridges", str(task_yaml)) in events
    assert ("cleanup_config",) in events
    assert events.count(("cleanup_mock_services",)) == 2

    # Container startup failure before Phase 4 must not kill unrelated mock services.
    events.clear()
    bad_runner = SimpleNamespace(
        start_container=lambda run_id: (_ for _ in ()).throw(RuntimeError("docker down")),
    )
    _stub_prompt_sandbox(monkeypatch, bad_runner)
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 1
    assert events == []
