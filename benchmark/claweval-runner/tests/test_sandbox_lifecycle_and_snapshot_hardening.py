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

"""Regression tests for sandbox task lifecycle, dynamic config, and snapshots."""

from __future__ import annotations

import atexit
import base64
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest


def _install_fake_claw_eval(
    monkeypatch: pytest.MonkeyPatch,
    task_def: SimpleNamespace,
    runner_cls: type,
) -> None:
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
    sys.modules["claw_eval.runner.sandbox_runner"].SandboxRunner = runner_cls


# ── _normalize_read_response ───────────────────────────────────────────────────


def test_normalize_read_response_skips_errors_and_malformed_frames() -> None:
    from ce_runner.sandbox import _normalize_read_response

    # Error payloads with stray frames must stay untouched.
    err_payload = {"error": "permission denied", "frames": [{"image_b64": "YWJj"}]}
    assert _normalize_read_response(err_payload) == err_payload

    status_err = {"status": "error", "frames": [{"image_b64": "YWJj"}]}
    assert _normalize_read_response(status_err) == status_err

    # Non-dict / non-list frames / empty frames must not raise.
    assert _normalize_read_response(["not", "a", "dict"]) == ["not", "a", "dict"]  # type: ignore[arg-type]
    non_list_frames = {"frames": "not-a-list"}
    assert _normalize_read_response(non_list_frames) == non_list_frames

    # Skip None/empty frames and extract the first valid frame with default mime.
    mixed = {
        "frames": [
            None,
            "bad-entry",
            {"image_b64": ""},
            {"image_b64": 12345},
            {"image_b64": "YWJj", "mime_type": None},
        ]
    }
    assert _normalize_read_response(mixed) == {
        "content": "YWJj",
        "encoding": "base64",
        "mime_type": "image/png",
    }


# ── collect_env_snapshot ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad_timeout",
    [None, 0, -5, "invalid", True, False, float("nan"), float("inf"), float("-inf")],
)
def test_collect_env_snapshot_handles_invalid_timeout_and_nullable_sections(
    monkeypatch: pytest.MonkeyPatch,
    bad_timeout: object,
) -> None:
    from ce_runner import sandbox as sandbox_mod

    seen_timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/exec":
            body = json.loads(request.content.decode("utf-8"))
            seen_timeouts.append(body["timeout_seconds"])
            return httpx.Response(200, json={"exit_code": 0, "stdout": "ok"})
        return httpx.Response(404, json={"error": "not found"})

    real_client = httpx.Client
    monkeypatch.setattr(
        sandbox_mod.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    # Nullable environment / commands / files should return empty snapshot safely.
    assert sandbox_mod.collect_env_snapshot(
        "http://sandbox.local",
        {
            "environment": None,
            "env_snapshot_commands": None,
            "env_snapshot_files": None,
        },
    ) == {}

    snap = sandbox_mod.collect_env_snapshot(
        "http://sandbox.local",
        {
            "environment": {"env_snapshot_timeout": bad_timeout},
            "env_snapshot_commands": ["echo hi"],
        },
    )
    assert seen_timeouts == [10.0]
    assert snap["cmd:echo hi"] == {"exit_code": 0, "stdout": "ok"}


def test_collects_injected_references_but_not_grader_scripts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ce_runner import sandbox

    reads = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/read"
        reads.append(json.loads(request.content)["path"])
        return httpx.Response(200, json={"frames": [{"image_b64": "UE5H"}]})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(sandbox.httpx, "Client", lambda **kw: client)
    outputs = ["/workspace/meme.png", "/workspace/fixtures/gt.png"]
    task = {
        "env_snapshot_files": outputs.copy(),
        "sandbox_grader_files": ["fixtures/gt.png", "verify.py", "fixtures/gt_2.png"],
    }
    snapshot = sandbox.collect_env_snapshot("http://sandbox.local", task)

    assert reads == [*outputs, "/workspace/fixtures/gt_2.png"]
    assert task["env_snapshot_files"] == outputs
    reference = snapshot["file:/workspace/fixtures/gt_2.png"]
    assert reference["encoding"] == "base64"
    assert reference["content"] == "UE5H"


@pytest.mark.parametrize(
    "failure", ["timeout", "invalid_json", "glob", "match", "missing", "empty"]
)
def test_snapshot_read_distinguishes_collection_failure_from_missing_output(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from ce_runner import sandbox

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/glob":
            if failure == "empty":
                return httpx.Response(200, json={"files": []})
            if failure == "glob":
                return httpx.Response(503)
            return httpx.Response(200, json={"files": [{"path": "/frame.png"}]})
        if failure == "timeout":
            raise httpx.ReadTimeout("", request=request)
        if failure == "invalid_json":
            return httpx.Response(200, content=b'{"frames":')
        if failure == "missing":
            return httpx.Response(200, json={"error": "File not found: /frame.png"})
        return httpx.Response(503, json={"detail": "unavailable"})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(sandbox.httpx, "Client", lambda **kw: client)
    pattern = "/*.png" if failure in {"glob", "match", "empty"} else "/frame.png"
    snap = sandbox.collect_env_snapshot(
        "http://sandbox.local", {"env_snapshot_files": [pattern]}
    )
    if failure == "empty":
        assert snap == {}
        return
    entry = snap["file:/*.png" if failure == "glob" else "file:/frame.png"]
    if failure == "missing":
        assert entry == {"error": "File not found: /frame.png"}
    else:
        assert entry["capture_failed"] is True
        assert entry["error"]


def test_collect_env_snapshot_isolates_http_errors_and_malformed_glob_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ce_runner import sandbox as sandbox_mod

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if request.url.path == "/exec":
            cmd = body["command"]
            if cmd == "bad_html":
                return httpx.Response(502, text="<html>Bad Gateway</html>")
            if cmd == "bad_list":
                return httpx.Response(200, json=["unexpected"])
            if cmd == "err_500":
                return httpx.Response(500, json={"error": "sandbox crashed"})
            return httpx.Response(200, json={"exit_code": 0, "stdout": "fine"})
        if request.url.path == "/glob":
            pattern = body["pattern"]
            if pattern == "/null/*":
                return httpx.Response(200, json={"files": None})
            if pattern == "/mixed/*":
                return httpx.Response(
                    200,
                    json={
                        "files": [
                            None,
                            "bad-string",
                            {"missing_path": True},
                            {"path": "/mixed/ok.png"},
                            {"path": "/mixed/fail.txt"},
                        ]
                    },
                )
            return httpx.Response(503, text="service unavailable")
        if request.url.path == "/read":
            path = body["path"]
            if path == "/mixed/ok.png":
                return httpx.Response(
                    200,
                    json={"frames": [{"image_b64": base64.b64encode(b"PNG").decode()}]},
                )
            if path == "/mixed/fail.txt":
                return httpx.Response(404, json={"detail": "missing file"})
            if path == "/direct/good.txt":
                return httpx.Response(200, json={"content": "hello", "encoding": "utf-8"})
            return httpx.Response(500, text="internal error")
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(
        sandbox_mod.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )

    snap = sandbox_mod.collect_env_snapshot(
        "http://sandbox.local",
        {
            "env_snapshot_commands": ["bad_html", "bad_list", "err_500", "good_cmd"],
            "env_snapshot_files": [
                "/null/*",
                "/err/*",
                "/mixed/*",
                "/direct/bad.txt",
                "/direct/good.txt",
            ],
        },
    )

    assert "HTTP 502" in snap["cmd:bad_html"]["error"]
    assert "unexpected JSON list" in snap["cmd:bad_list"]["error"]
    assert "HTTP 500" in snap["cmd:err_500"]["error"]
    assert "sandbox crashed" in snap["cmd:err_500"]["error"]
    assert snap["cmd:good_cmd"] == {"exit_code": 0, "stdout": "fine"}

    assert snap["file:/null/*"]["capture_failed"] is True
    assert snap["file:/mixed/*"]["capture_failed"] is True
    assert "HTTP 503" in snap["file:/err/*"]["error"]
    assert snap["file:/mixed/ok.png"] == {
        "content": base64.b64encode(b"PNG").decode(),
        "encoding": "base64",
        "mime_type": "image/png",
    }
    assert "HTTP 404" in snap["file:/mixed/fail.txt"]["error"]
    assert "missing file" in snap["file:/mixed/fail.txt"]["error"]
    assert "HTTP 500" in snap["file:/direct/bad.txt"]["error"]
    assert snap["file:/direct/good.txt"] == {"content": "hello", "encoding": "utf-8"}


# ── save_env_snapshot ──────────────────────────────────────────────────────────


def test_save_env_snapshot_preserves_json_and_disambiguates_duplicate_names(
    tmp_path: Path,
) -> None:
    from ce_runner.sandbox import save_env_snapshot

    trace_path = tmp_path / "T_SNAP_1.jsonl"
    snapshot = {
        "cmd:unicode": {"stdout": "中文测试 ✅"},
        "file:/work/env_snapshot.json": {
            "encoding": "base64",
            "content": base64.b64encode(b"FAKE-SNAPSHOT-BYTES").decode(),
        },
        "file:/a/chart.png": {
            "encoding": "base64",
            "content": base64.b64encode(b"chart-a").decode(),
        },
        "file:/b/chart.png": {
            "encoding": "base64",
            "content": base64.b64encode(b"chart-b").decode(),
        },
        "file:/c/chart.png": {
            "encoding": "base64",
            "content": base64.b64encode(b"chart-c").decode(),
        },
        "file:C:\\win\\shot.png": {
            "encoding": "base64",
            "content": base64.b64encode(b"win-shot").decode(),
        },
        "file:../..": {
            "encoding": "base64",
            "content": base64.b64encode(b"ignored").decode(),
        },
        "file:/bad/corrupt.png": {
            "encoding": "base64",
            "content": "!!!not-valid-base64!!!",
        },
    }

    out_json = Path(save_env_snapshot(snapshot, str(trace_path), "T_SNAP"))
    snapshot_dir = out_json.parent

    # env_snapshot.json must remain valid UTF-8 JSON and not be clobbered.
    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert loaded["cmd:unicode"]["stdout"] == "中文测试 ✅"

    # Colliding env_snapshot.json binary file is disambiguated instead of overwriting.
    assert (snapshot_dir / "env_snapshot_2.json").read_bytes() == b"FAKE-SNAPSHOT-BYTES"

    # Duplicate basenames from distinct paths all survive under deterministic names.
    assert (snapshot_dir / "chart.png").read_bytes() == b"chart-a"
    assert (snapshot_dir / "chart_2.png").read_bytes() == b"chart-b"
    assert (snapshot_dir / "chart_3.png").read_bytes() == b"chart-c"
    assert (snapshot_dir / "shot.png").read_bytes() == b"win-shot"

    # No stray temp files remain after atomic write.
    assert not list(snapshot_dir.glob("*.tmp"))


# ── execute_task_sandbox teardown & dynamic OPENCLAW_CONFIG ───────────────────


@pytest.mark.parametrize("reset_status", [204, 503])
def test_single_task_clears_probe_before_gateway_start(
    tmp_path, monkeypatch, reset_status
):
    from ce_runner import infra, sandbox

    task = tmp_path / "task.yaml"
    task.write_text(
        "task_id: T_PROBE\nservices:\n  - name: contacts\n    port: 9103\n"
        "    health_check: http://localhost:9103/contacts/search\n"
        "    reset_endpoint: http://localhost:9103/contacts/reset\n",
        encoding="utf-8",
    )
    definition = SimpleNamespace(task_id="T_PROBE", sandbox_files=[])
    runner = Mock()
    runner.start_container.return_value = SimpleNamespace(sandbox_url="unused")
    runner.inject_files.return_value = 0
    _install_fake_claw_eval(monkeypatch, definition, Mock(return_value=runner))
    monkeypatch.setattr(
        infra, "configure_tools", Mock(return_value=("agent", None, None))
    )
    monkeypatch.setattr(infra, "cleanup_mock_services", Mock())
    monkeypatch.setattr(infra, "kill_mcp_bridges", Mock())
    gateway = Mock(return_value=False)
    monkeypatch.setattr(infra, "restart_gateway", gateway)

    audit = []

    def post(url, **kwargs):
        if url.endswith("/search"):
            audit.append("search")
            return httpx.Response(200)
        if reset_status == 204:
            audit.clear()
        return httpx.Response(reset_status)

    monkeypatch.setattr(httpx, "post", post)
    result = sandbox.execute_task_sandbox(str(task), str(tmp_path), str(tmp_path), {})
    runner.stop_container.assert_called_once()
    if reset_status == 204:
        gateway.assert_called_once()
        assert audit == []
    else:
        gateway.assert_not_called()
        assert "reset contacts returned HTTP 503" in result["error"]


def test_execute_task_sandbox_stops_container_and_cleans_resources_on_teardown_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ce_runner import infra as infra_mod
    from ce_runner import sandbox as sandbox_mod

    task_dir = tmp_path / "task"
    task_dir.mkdir()
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text("task_id: T_TEARDOWN\nuser_agent: null\n", encoding="utf-8")
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()

    events: list[tuple[str, object]] = []
    task_def = SimpleNamespace(
        task_id="T_TEARDOWN",
        sandbox_files=[],
        sandbox_grader_files=[],
        local_grader_files=[],
    )

    class FakeRunner:
        def __init__(self, _cfg):
            pass

        def start_container(self, run_id: str):
            events.append(("start_container", run_id))
            return SimpleNamespace(sandbox_url="http://127.0.0.1:9998", run_id=run_id)

        def inject_files(self, _handle, _task_def, task_dir: str = ""):
            return 0

        def stop_container(self, _handle):
            events.append(("stop_container", True))

    _install_fake_claw_eval(monkeypatch, task_def, FakeRunner)

    custom_cfg = str(tmp_path / "custom" / "openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG", custom_cfg)

    class FakeInjector:
        def cleanup(self, ctx, skip_dirs: bool = False):
            events.append(("injector.cleanup", (ctx.agent_id, skip_dirs)))

    fake_ctx = SimpleNamespace(agent_id="claweval-t_teardown", config_path=custom_cfg)
    seen_gateway_cfg: list[str] = []

    monkeypatch.setattr(
        infra_mod,
        "configure_tools",
        lambda *_a, **_kw: ("claweval-t_teardown", FakeInjector(), fake_ctx),
    )

    mock_cleanup_calls = {"n": 0}

    def flaky_cleanup_mock():
        mock_cleanup_calls["n"] += 1
        events.append(("cleanup_mock_services", mock_cleanup_calls["n"]))
        if mock_cleanup_calls["n"] == 2:
            raise RuntimeError("ps failed during teardown")

    monkeypatch.setattr(infra_mod, "cleanup_mock_services", flaky_cleanup_mock)
    monkeypatch.setattr(
        infra_mod,
        "kill_mcp_bridges",
        lambda path=None: events.append(("kill_mcp_bridges", path)) or 1,
    )
    monkeypatch.setattr(infra_mod, "reset_services", lambda *_a, **_kw: None)
    monkeypatch.setattr(infra_mod, "start_mock_services", lambda *_a, **_kw: None)

    def fake_restart_gateway(cfg_path: str, _port: int):
        seen_gateway_cfg.append(cfg_path)
        return False

    monkeypatch.setattr(infra_mod, "restart_gateway", fake_restart_gateway)

    res = sandbox_mod.execute_task_sandbox(
        str(task_yaml),
        str(task_dir),
        str(trace_dir),
        model_config={},
        skip_cleanup_dirs=True,
    )

    assert res == {"task_id": "T_TEARDOWN", "error": "Gateway restart timed out"}
    assert seen_gateway_cfg == [custom_cfg]
    assert ("kill_mcp_bridges", str(task_yaml)) in events
    assert ("injector.cleanup", ("claweval-t_teardown", True)) in events
    assert events[-1] == ("stop_container", True)


def test_execute_task_sandbox_stops_container_if_handle_attr_fails_and_on_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ce_runner import infra as infra_mod
    from ce_runner import sandbox as sandbox_mod

    task_dir = tmp_path / "task"
    task_dir.mkdir()
    task_yaml = task_dir / "task.yaml"
    task_yaml.write_text("task_id: T_EARLY_FAIL\n", encoding="utf-8")
    trace_dir = tmp_path / "traces"
    trace_dir.mkdir()

    stopped: list[object] = []
    task_def = SimpleNamespace(
        task_id="T_EARLY_FAIL",
        sandbox_files=[],
        sandbox_grader_files=[],
        local_grader_files=[],
    )

    class BrokenHandle:
        @property
        def sandbox_url(self) -> str:
            raise RuntimeError("handle missing url")

    class FakeRunner:
        def __init__(self, _cfg):
            pass

        def start_container(self, run_id: str):
            return BrokenHandle()

        def stop_container(self, handle):
            stopped.append(handle)

    _install_fake_claw_eval(monkeypatch, task_def, FakeRunner)
    monkeypatch.setattr(infra_mod, "cleanup_mock_services", lambda: 0)
    monkeypatch.setattr(infra_mod, "kill_mcp_bridges", lambda _p=None: 0)

    res = sandbox_mod.execute_task_sandbox(
        str(task_yaml), str(task_dir), str(trace_dir), model_config={}
    )
    assert res == {"task_id": "T_EARLY_FAIL", "error": "handle missing url"}
    assert len(stopped) == 1

    # Now verify KeyboardInterrupt in teardown step 1 still runs stop_container
    # and re-raises KeyboardInterrupt cleanly.
    teardown_order: list[str] = []

    class GoodRunner:
        def __init__(self, _cfg):
            pass

        def start_container(self, run_id: str):
            return SimpleNamespace(sandbox_url="http://127.0.0.1:9997", run_id=run_id)

        def inject_files(self, _handle, _task_def, task_dir: str = ""):
            return 0

        def stop_container(self, _handle):
            teardown_order.append("stop_container")

    _install_fake_claw_eval(monkeypatch, task_def, GoodRunner)
    monkeypatch.setattr(infra_mod, "configure_tools", lambda *_a, **_kw: ("agent1", None, None))
    calls = {"n": 0}

    def interrupt_on_teardown():
        calls["n"] += 1
        if calls["n"] == 2:
            teardown_order.append("cleanup_mock_interrupt")
            raise KeyboardInterrupt("ctrl-c")
        return 0

    monkeypatch.setattr(infra_mod, "cleanup_mock_services", interrupt_on_teardown)
    monkeypatch.setattr(
        infra_mod,
        "kill_mcp_bridges",
        lambda _p=None: teardown_order.append("kill_mcp_bridges") or 0,
    )
    monkeypatch.setattr(infra_mod, "reset_services", lambda *_a, **_kw: None)
    monkeypatch.setattr(infra_mod, "start_mock_services", lambda *_a, **_kw: None)
    monkeypatch.setattr(infra_mod, "restart_gateway", lambda *_a, **_kw: False)

    with pytest.raises(KeyboardInterrupt, match="ctrl-c"):
        sandbox_mod.execute_task_sandbox(
            str(task_yaml), str(task_dir), str(trace_dir), model_config={}
        )
    assert teardown_order == [
        "cleanup_mock_interrupt",
        "kill_mcp_bridges",
        "stop_container",
    ]


# ── run_task.py config, dynamic OPENCLAW_CONFIG & atexit lifecycle ────────────


def test_run_task_config_getters_handle_nullable_sections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ce_runner import run_task

    monkeypatch.setenv("JUDGE_API_KEY", "j-key")
    monkeypatch.setenv("JUDGE_BASE_URL", "https://judge.example")
    monkeypatch.setenv("JUDGE_MODEL_ID", "j-model")
    monkeypatch.setenv("MODEL_API_KEY", "m-key")
    monkeypatch.setenv("MODEL_BASE_URL", "https://model.example")
    monkeypatch.setenv("MODEL_ID", "m-model")

    nullable_cfg = {
        "judge": None,
        "model": None,
        "user_agent_model": None,
        "runner": None,
    }
    assert run_task.get_judge_config(nullable_cfg) == {
        "api_key": "j-key",
        "base_url": "https://judge.example",
        "model": "j-model",
    }
    assert run_task.get_model_config(nullable_cfg) == {
        "api_key": "m-key",
        "base_url": "https://model.example",
        "model_id": "m-model",
    }
    assert run_task.get_user_agent_config(nullable_cfg) == {
        "api_key": "j-key",
        "base_url": "https://judge.example",
        "model_id": "j-model",
    }
    assert run_task.get_judge_config(None) == {  # type: ignore[arg-type]
        "api_key": "j-key",
        "base_url": "https://judge.example",
        "model": "j-model",
    }


def test_run_single_phase1_error_respects_skip_cleanup_dirs_and_dynamic_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ce_runner import run_task

    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T_ERR\n", encoding="utf-8")
    cfg_yaml = tmp_path / "config.yaml"
    cfg_yaml.write_text(
        "runner:\n  skip_cleanup_agent_dirs: true\njudge: null\nmodel: null\n",
        encoding="utf-8",
    )
    dynamic_openclaw_cfg = str(tmp_path / "isolated" / "openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG", dynamic_openclaw_cfg)

    registered_callbacks: list = []
    unregistered_callbacks: list = []
    monkeypatch.setattr(atexit, "register", lambda fn: registered_callbacks.append(fn) or fn)
    monkeypatch.setattr(atexit, "unregister", lambda fn: unregistered_callbacks.append(fn))

    seen_gateway_cfg: list[str] = []
    seen_exec_kwargs: list[dict] = []
    cleanup_calls: list[dict] = []

    monkeypatch.setattr(run_task, "require_valid_config", lambda *_a, **_kw: None)
    monkeypatch.setattr(run_task, "make_trace_dir", lambda _p: str(tmp_path / "traces"))
    monkeypatch.setattr(
        run_task,
        "check_gateway",
        lambda cfg_path: seen_gateway_cfg.append(cfg_path) or 18789,
    )

    def fake_exec(*_a, **kwargs):
        seen_exec_kwargs.append(kwargs)
        return {"task_id": "T_ERR", "error": "agent failed"}

    monkeypatch.setattr(run_task, "execute_task_sandbox", fake_exec)
    monkeypatch.setattr(
        run_task,
        "cleanup_config",
        lambda **kwargs: cleanup_calls.append(kwargs),
    )

    args = SimpleNamespace(
        task=str(task_yaml),
        timeout=30,
        config=str(cfg_yaml),
        sandbox_image=None,
        trace_prefix="test",
    )
    with pytest.raises(SystemExit) as exc_info:
        run_task.run_single(args)

    assert exc_info.value.code == 1
    assert seen_gateway_cfg == [dynamic_openclaw_cfg]
    assert seen_exec_kwargs[0]["config_path"] == dynamic_openclaw_cfg
    assert seen_exec_kwargs[0]["skip_cleanup_dirs"] is True
    assert cleanup_calls == [
        {"config_path": dynamic_openclaw_cfg, "skip_dirs": True}
    ]
    assert len(registered_callbacks) == 1
    assert unregistered_callbacks == registered_callbacks

    # Even if an atexit handler reference were invoked later, _cleanup_done prevents
    # wiping debug dirs with skip_dirs=False.
    registered_callbacks[0]()
    assert len(cleanup_calls) == 1


@pytest.mark.parametrize("skip_cleanup_agent_dirs", [None, True])
def test_run_single_emergency_cleanup_reaps_mcp_bridges_and_uses_dynamic_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skip_cleanup_agent_dirs: bool | None,
) -> None:
    from ce_runner import run_task

    task_yaml = tmp_path / "task.yaml"
    task_yaml.write_text("task_id: T_CRASH\n", encoding="utf-8")
    dynamic_openclaw_cfg = str(tmp_path / "state" / "openclaw.json")
    monkeypatch.setenv("OPENCLAW_CONFIG", dynamic_openclaw_cfg)

    config_path = None
    if skip_cleanup_agent_dirs is not None:
        cfg_yaml = tmp_path / "config.yaml"
        cfg_yaml.write_text(
            "runner:\n  skip_cleanup_agent_dirs: true\njudge: null\nmodel: null\n",
            encoding="utf-8",
        )
        config_path = str(cfg_yaml)

    registered_callbacks: list = []
    monkeypatch.setattr(atexit, "register", lambda fn: registered_callbacks.append(fn) or fn)
    monkeypatch.setattr(atexit, "unregister", lambda fn: None)

    monkeypatch.setattr(run_task, "require_valid_config", lambda *_a, **_kw: None)
    monkeypatch.setattr(run_task, "make_trace_dir", lambda _p: str(tmp_path / "traces"))
    monkeypatch.setattr(run_task, "check_gateway", lambda _cfg: 18789)

    def crashing_exec(*_a, **_kw):
        raise KeyboardInterrupt("abort mid-run")

    monkeypatch.setattr(run_task, "execute_task_sandbox", crashing_exec)

    events: list[tuple[str, object]] = []
    monkeypatch.setattr(
        run_task,
        "cleanup_mock_services",
        lambda: events.append(("cleanup_mock_services", None)) or 0,
    )
    monkeypatch.setattr(
        run_task,
        "kill_mcp_bridges",
        lambda path=None: events.append(("kill_mcp_bridges", path)) or 0,
    )
    monkeypatch.setattr(
        run_task,
        "cleanup_config",
        lambda **kwargs: events.append(("cleanup_config", kwargs)),
    )

    args = SimpleNamespace(
        task=str(task_yaml),
        timeout=30,
        config=config_path,
        sandbox_image=None,
        trace_prefix="test",
    )
    with pytest.raises(KeyboardInterrupt, match="abort mid-run"):
        run_task.run_single(args)

    assert len(registered_callbacks) == 1
    registered_callbacks[0]()
    assert events == [
        ("cleanup_mock_services", None),
        ("kill_mcp_bridges", str(task_yaml.resolve())),
        (
            "cleanup_config",
            {
                "config_path": dynamic_openclaw_cfg,
                "skip_dirs": bool(skip_cleanup_agent_dirs),
            },
        ),
    ]
