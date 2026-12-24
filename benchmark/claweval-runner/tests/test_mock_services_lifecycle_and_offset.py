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

"""Deterministic unit tests for mock service lifecycle, rlimit launcher, and port offset."""

from __future__ import annotations

import asyncio
import builtins
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from ce_runner import _service_exec, mcp_mock_services, parallel
from ce_runner.mcp_mock_services import (
    AuditHTTPServer,
    MockServiceManager,
    _parse_command,
    _shift_url,
)


def _write_yaml(tmp_path: Path, content: str, rel: str = "tasks/T001/task.yaml") -> Path:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


# ── _service_exec.py ─────────────────────────────────────────────────────────


def test_service_exec_exits_2_when_no_command(monkeypatch) -> None:
    monkeypatch.setattr(_service_exec.sys, "argv", ["_service_exec.py"])
    with pytest.raises(SystemExit) as exc:
        _service_exec.main()
    assert exc.value.code == 2


def test_service_exec_clamps_rlimit_as_to_lower_hard_limit(monkeypatch) -> None:
    recorded_limits: list[tuple[int, tuple[int, int]]] = []
    lower_hard = 256 * 1024 * 1024
    fake_resource = SimpleNamespace(
        RLIMIT_AS=9,
        RLIM_INFINITY=-1,
        getrlimit=lambda _res: (128 * 1024 * 1024, lower_hard),
        setrlimit=lambda res, val: recorded_limits.append((res, val)),
    )
    exec_calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(_service_exec, "resource", fake_resource)
    monkeypatch.setattr(_service_exec.sys, "argv", ["_service_exec.py", "python", "-V"])
    monkeypatch.setattr(_service_exec.os, "execvp", lambda f, a: exec_calls.append((f, a)))

    _service_exec.main()

    assert recorded_limits == [(9, (lower_hard, lower_hard))]
    assert exec_calls == [("python", ["python", "-V"])]


@pytest.mark.parametrize("hard_limit", [-1, 1024 * 1024 * 1024])
def test_service_exec_keeps_512mib_when_hard_unlimited_or_higher(
    monkeypatch, hard_limit: int
) -> None:
    recorded_limits: list[tuple[int, tuple[int, int]]] = []
    fake_resource = SimpleNamespace(
        RLIMIT_AS=9,
        RLIM_INFINITY=-1,
        getrlimit=lambda _res: (-1, hard_limit),
        setrlimit=lambda res, val: recorded_limits.append((res, val)),
    )
    monkeypatch.setattr(_service_exec, "resource", fake_resource)
    monkeypatch.setattr(_service_exec.sys, "argv", ["_service_exec.py", "echo", "ok"])
    monkeypatch.setattr(_service_exec.os, "execvp", lambda f, a: None)

    _service_exec.main()

    expected = 512 * 1024 * 1024
    assert recorded_limits == [(9, (expected, expected))]


def test_service_exec_runs_when_resource_module_absent(monkeypatch) -> None:
    exec_calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(_service_exec, "resource", None)
    monkeypatch.setattr(_service_exec.sys, "argv", ["_service_exec.py", "python", "-c", "pass"])
    monkeypatch.setattr(_service_exec.os, "execvp", lambda f, a: exec_calls.append((f, a)))

    _service_exec.main()

    assert exec_calls == [("python", ["python", "-c", "pass"])]


# ── Shared loopback URL port shifting ────────────────────────────────────────


def test_shift_url_handles_all_loopback_hosts_and_empty() -> None:
    assert parallel._shift_url is _shift_url
    assert _shift_url(None, 50) == ""
    assert _shift_url("", 50) == ""
    assert _shift_url("http://localhost:9100/health", 0) == "http://localhost:9100/health"
    assert _shift_url("http://localhost:9100/health", 50) == "http://localhost:9150/health"
    assert _shift_url("http://127.0.0.1:9100/health", 50) == "http://127.0.0.1:9150/health"
    assert _shift_url("http://[::1]:9100/health", 50) == "http://[::1]:9150/health"
    assert _shift_url("http://example.com:9100/health", 50) == "http://example.com:9100/health"
    assert _shift_url("http://my-localhost:9100/health", 50) == "http://my-localhost:9100/health"


def test_parse_command_preserves_quoted_arguments() -> None:
    tokens = _parse_command('python -c "import time; print(1)" --flag')
    assert tokens == ["python", "-c", "import time; print(1)", "--flag"]


# ── parallel.py ──────────────────────────────────────────────────────────────


def test_parallel_start_handles_nullables_quoted_cmd_and_stringifies_env(
    tmp_path: Path, monkeypatch
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: api
    port: 9100
    command: 'python -c "import time; time.sleep(1)"'
    health_check: http://127.0.0.1:9100/health
    health_check_method: get
    env:
      COUNT: 42
      DATA_PATH: tasks/T001/data.json
      IGNORED: null
""",
    )
    spawned_calls: list[tuple[list[str], dict[str, str]]] = []
    probe_urls: list[str] = []

    def fake_get(url, **kwargs):
        probe_urls.append(url)
        return MagicMock(status_code=200 if len(probe_urls) >= 2 else 503)

    def fake_popen(argv, **kwargs):
        spawned_calls.append((argv, kwargs["env"]))
        proc = MagicMock()
        proc.poll.return_value = None
        return proc

    monkeypatch.setattr(parallel.httpx, "get", fake_get)
    monkeypatch.setattr(parallel.subprocess, "Popen", fake_popen)

    parallel.start_mock_services_with_offset(str(task_yaml), str(task_yaml.parent), 50)

    assert probe_urls == [
        "http://127.0.0.1:9150/health",
        "http://127.0.0.1:9150/health",
    ]
    assert len(spawned_calls) == 1
    argv, env = spawned_calls[0]
    assert argv[2:] == ["python", "-c", "import time; time.sleep(1)"]
    assert env["PORT"] == "9150"
    assert env["COUNT"] == "42"
    assert env["DATA_PATH"] == os.path.join(str(tmp_path), "tasks/T001/data.json")
    assert "IGNORED" not in env


def test_parallel_start_skips_precheck_without_health_check_and_detects_crash(
    tmp_path: Path, monkeypatch
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: worker-ok
    port: 9100
    command: python worker.py
""",
    )
    http_called = MagicMock(side_effect=AssertionError("HTTP check should not run"))
    monkeypatch.setattr(parallel.httpx, "post", http_called)
    monkeypatch.setattr(parallel.httpx, "get", http_called)

    proc_ok = MagicMock()
    proc_ok.poll.return_value = None
    monkeypatch.setattr(parallel.subprocess, "Popen", lambda *a, **k: proc_ok)
    parallel.start_mock_services_with_offset(str(task_yaml), str(task_yaml.parent), 0)
    http_called.assert_not_called()

    proc_fail = MagicMock()
    proc_fail.poll.return_value = 3
    monkeypatch.setattr(parallel.subprocess, "Popen", lambda *a, **k: proc_fail)
    with pytest.raises(RuntimeError, match="exited prematurely with code 3"):
        parallel.start_mock_services_with_offset(str(task_yaml), str(task_yaml.parent), 0)
    proc_fail.terminate.assert_called_once()


def test_parallel_start_aborts_on_premature_exit_and_terminates_in_reverse_order(
    tmp_path: Path, monkeypatch
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: first
    port: 9100
    command: python first.py
    health_check: http://localhost:9100/health
    health_check_method: GET
    ready_timeout: 20
  - name: second
    port: 9101
    command: python second.py
    health_check: http://[::1]:9101/health
    health_check_method: GET
    ready_timeout: 20
""",
    )
    stop_order: list[str] = []

    class FakeProc:
        def __init__(self, label: str, exit_code: int | None, hang_on_term: bool = False):
            self.label = label
            self._exit_code = exit_code
            self._hang = hang_on_term

        def poll(self):
            return self._exit_code

        def terminate(self):
            stop_order.append(f"term:{self.label}")

        def wait(self, timeout=None):
            if self._hang and timeout == 3:
                raise subprocess.TimeoutExpired(cmd=self.label, timeout=timeout)
            return 0

        def kill(self):
            stop_order.append(f"kill:{self.label}")

    procs = [FakeProc("first", None, hang_on_term=True), FakeProc("second", 1)]
    spawn_idx = {"i": 0}

    def fake_popen(*args, **kwargs):
        p = procs[spawn_idx["i"]]
        spawn_idx["i"] += 1
        return p

    first_probes = {"n": 0}

    def fake_get(url, **kwargs):
        if ":9150/" in url:
            first_probes["n"] += 1
            return MagicMock(status_code=200 if first_probes["n"] >= 2 else 503)
        return MagicMock(status_code=503)

    sleep_calls: list[float] = []
    monkeypatch.setattr(parallel.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(parallel.httpx, "get", fake_get)
    monkeypatch.setattr(parallel.time, "sleep", lambda s: sleep_calls.append(s))

    with pytest.raises(RuntimeError, match="exited prematurely with code 1"):
        parallel.start_mock_services_with_offset(str(task_yaml), str(task_yaml.parent), 50)

    # Should abort immediately without looping/sleeping on the dead process
    assert sleep_calls == []
    assert stop_order == ["term:second", "term:first", "kill:first"]


def test_parallel_reset_shifts_all_loopback_hosts_and_handles_null_services(
    tmp_path: Path, monkeypatch
) -> None:
    null_yaml = _write_yaml(tmp_path, "task_id: T000\nservices: null\n", rel="tasks/T000/task.yaml")
    parallel.reset_services_with_offset(str(null_yaml), 50)

    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: svc1
    reset_endpoint: http://localhost:9100/s1/reset
  - name: svc2
    reset_endpoint: http://127.0.0.1:9101/s2/reset
  - name: svc3
    reset_endpoint: http://[::1]:9102/s3/reset
""",
    )
    posted: list[tuple[str, dict | None]] = []
    monkeypatch.setattr(
        parallel.httpx,
        "post",
        lambda url, json=None, timeout=None, **kwargs: (posted.append((url, json)), MagicMock(status_code=200))[1],
    )

    parallel.reset_services_with_offset(str(task_yaml), 100)

    assert posted == [
        ("http://localhost:9200/s1/reset", {}),
        ("http://127.0.0.1:9201/s2/reset", {}),
        ("http://[::1]:9202/s3/reset", {}),
    ]


# ── MockServiceManager init, lifecycle, and schema ───────────────────────────


def test_manager_reads_utf8_guards_nullables_and_uses_first_match_endpoint(
    tmp_path: Path,
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
task_id: 中文任务
services: null
tools:
  - name: fetch_item
    description: 获取条目
    input_schema: null
tool_endpoints:
  - tool_name: fetch_item
    url: http://[::1]:9100/items
    method: get
  - tool_name: fetch_item
    url: http://[::1]:9999/should_not_win
    method: post
""",
    )
    mgr = MockServiceManager(task_yaml, port_offset=50)

    assert mgr.task["task_id"] == "中文任务"
    assert mgr.services == []
    assert len(mgr.tool_endpoints) == 1
    assert mgr.tool_endpoints[0]["endpoint_url"] == "http://[::1]:9150/items"
    assert mgr.tool_endpoints[0]["endpoint_method"] == "GET"


def test_manager_start_all_cleans_up_on_error_and_stop_all_is_fault_tolerant(
    tmp_path: Path, monkeypatch
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: s1
    port: 9100
    command: python s1.py
  - name: s2
    port: 9101
    command: python s2.py
""",
    )
    mgr = MockServiceManager(task_yaml)

    proc1 = MagicMock()
    proc1.poll.return_value = None
    proc2 = MagicMock()
    proc2.poll.return_value = None
    proc2.terminate.side_effect = OSError("already gone")
    proc2.wait.side_effect = subprocess.TimeoutExpired(cmd="s2", timeout=3)

    spawn_count = {"n": 0}

    def fake_popen(*args, **kwargs):
        spawn_count["n"] += 1
        if spawn_count["n"] == 1:
            return proc1
        raise OSError("spawn failed")

    monkeypatch.setattr(mcp_mock_services.subprocess, "Popen", fake_popen)

    with pytest.raises(OSError, match="spawn failed"):
        mgr.start_all()

    proc1.terminate.assert_called_once()
    assert mgr.processes == []

    # Fault-tolerant stop_all across multiple processes
    mgr.processes = [proc1, proc2]
    mgr.stop_all()
    proc2.kill.assert_called_once()
    assert proc1.terminate.call_count == 2
    assert mgr.processes == []


def test_manager_wait_health_aborts_early_on_premature_exit(
    tmp_path: Path, monkeypatch
) -> None:
    task_yaml = _write_yaml(tmp_path, "task_id: T1\nservices: []\n")
    mgr = MockServiceManager(task_yaml)
    monkeypatch.setattr(mgr, "_is_healthy", lambda url, method: False)

    sleep_calls: list[float] = []
    monkeypatch.setattr(mcp_mock_services.time, "sleep", lambda s: sleep_calls.append(s))

    dead_proc = MagicMock()
    dead_proc.poll.return_value = 2

    ok = mgr._wait_health("http://localhost:9100/health", "GET", timeout=30, proc=dead_proc)
    assert ok is False
    assert sleep_calls == []


def test_manager_start_service_spawns_without_health_check_and_parses_cmd_and_env(
    tmp_path: Path, monkeypatch
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: bg
    port: 9100
    command: 'python -c "print(123)"'
    env:
      WORKERS: 4
      DATA: tasks/T001/in.json
      EMPTY: null
""",
    )
    mgr = MockServiceManager(task_yaml, port_offset=20)
    captured: list[tuple[list[str], dict[str, str]]] = []

    def fake_popen(cmd, **kwargs):
        captured.append((cmd, kwargs["env"]))
        proc = MagicMock()
        proc.poll.return_value = None
        return proc

    monkeypatch.setattr(mcp_mock_services.subprocess, "Popen", fake_popen)
    mgr.start_all()

    assert len(captured) == 1
    cmd, env = captured[0]
    assert cmd == ["python", "-c", "print(123)"]
    assert env["PORT"] == "9120"
    assert env["WORKERS"] == "4"
    assert env["DATA"] == str(tmp_path / "tasks/T001/in.json")
    assert "EMPTY" not in env


# ── call_tool() ──────────────────────────────────────────────────────────────


def test_call_tool_preserves_declared_kwargs_and_unwraps_legacy(
    tmp_path: Path, monkeypatch
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: svc
    port: 9100
tools:
  - name: with_kwargs
    input_schema:
      type: object
      properties:
        kwargs:
          type: object
  - name: legacy_tool
    input_schema:
      type: object
      properties:
        query:
          type: string
tool_endpoints:
  - tool_name: with_kwargs
    url: http://localhost:9100/run
    method: post
  - tool_name: legacy_tool
    url: http://localhost:9100/search
    method: post
""",
    )
    mgr = MockServiceManager(task_yaml)
    sent: list[tuple[str, str, dict | None, dict | None]] = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def request(self, method, url, params=None, json=None):
            sent.append((method, url, params, json))
            resp = MagicMock()
            resp.status_code = 200
            resp.content = b'{"ok": true}'
            resp.json.return_value = {"ok": True}
            return resp

    monkeypatch.setattr(mcp_mock_services.httpx, "AsyncClient", FakeAsyncClient)

    asyncio.run(mgr.call_tool("with_kwargs", kwargs={"nested": 1}))
    asyncio.run(mgr.call_tool("legacy_tool", kwargs='{"query": "hello"}'))

    assert sent == [
        ("POST", "http://localhost:9100/run", None, {"kwargs": {"nested": 1}}),
        ("POST", "http://localhost:9100/search", None, {"query": "hello"}),
    ]


def test_call_tool_methods_and_empty_or_non_json_responses_recorded_in_audit(
    tmp_path: Path, monkeypatch
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: api
    port: 9100
tools:
  - name: get_it
  - name: head_it
  - name: put_it
  - name: del_it
tool_endpoints:
  - tool_name: get_it
    url: http://127.0.0.1:9100/items
    method: get
  - tool_name: head_it
    url: http://127.0.0.1:9100/items
    method: head
  - tool_name: put_it
    url: http://127.0.0.1:9100/items/1
    method: put
  - tool_name: del_it
    url: http://127.0.0.1:9100/items/1
    method: delete
""",
    )
    mgr = MockServiceManager(task_yaml)
    recorded_reqs: list[tuple[str, dict | None, dict | None]] = []
    responses = [
        SimpleNamespace(status_code=200, content=b"plain text", text="plain text", json=lambda: (_ for _ in ()).throw(ValueError("bad json"))),
        SimpleNamespace(status_code=204, content=b"", text="", json=lambda: (_ for _ in ()).throw(ValueError("empty"))),
        SimpleNamespace(status_code=200, content=b'{"updated": true}', text='{"updated": true}', json=lambda: {"updated": True}),
        SimpleNamespace(status_code=204, content=b"", text="", json=lambda: (_ for _ in ()).throw(ValueError("empty"))),
    ]

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def request(self, method, url, params=None, json=None):
            recorded_reqs.append((method, params, json))
            return responses.pop(0)

    monkeypatch.setattr(mcp_mock_services.httpx, "AsyncClient", FakeAsyncClient)

    r_get = json.loads(asyncio.run(mgr.call_tool("get_it", page=1)))
    r_head = json.loads(asyncio.run(mgr.call_tool("head_it", check=1)))
    r_put = json.loads(asyncio.run(mgr.call_tool("put_it", name="new")))
    r_del = json.loads(asyncio.run(mgr.call_tool("del_it", force=True)))

    assert recorded_reqs == [
        ("GET", {"page": 1}, None),
        ("HEAD", {"check": 1}, None),
        ("PUT", None, {"name": "new"}),
        ("DELETE", None, {"force": True}),
    ]
    assert r_get == {"status_code": 200, "body": "plain text"}
    assert r_head == {}
    assert r_put == {"updated": True}
    assert r_del == {}
    assert len(mgr.audit_log) == 4


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (429, {"error": "rate_limit_exceeded"}),
        (500, {"error": "internal_server_error"}),
        (200, {"error": "Message not found"}),
    ],
)
def test_call_tool_preserves_body_and_records_http_status(
    tmp_path: Path, monkeypatch, status: int, body: dict
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: svc
    port: 9100
tools:
  - name: read_it
tool_endpoints:
  - tool_name: read_it
    url: http://localhost:9100/read
    method: post
""",
    )
    mgr = MockServiceManager(task_yaml)
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json=body))
    client = httpx.AsyncClient(transport=transport)
    monkeypatch.setattr(mcp_mock_services.httpx, "AsyncClient", lambda *a, **k: client)

    text = asyncio.run(mgr.call_tool("read_it", message_id="m1"))

    assert json.loads(text) == body
    assert mgr.audit_log[-1]["status"] == status
    call = mgr.get_audit_data()["svc"]["calls"][0]
    assert call["tool"] == "read_it"
    assert call["status"] == status
    assert call["response_body"] == body


def test_call_tool_records_transport_failure_as_failed_audit_call(
    tmp_path: Path, monkeypatch
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: svc
    port: 9100
tools:
  - name: read_it
tool_endpoints:
  - tool_name: read_it
    url: http://localhost:9100/read
    method: post
""",
    )
    mgr = MockServiceManager(task_yaml)

    def fail(request):
        raise httpx.ConnectError("connection refused", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(fail))
    monkeypatch.setattr(mcp_mock_services.httpx, "AsyncClient", lambda *a, **k: client)

    text = asyncio.run(mgr.call_tool("read_it", message_id="m1"))

    assert json.loads(text)["error"].startswith("Call failed:")
    assert mgr.audit_log[-1]["status"] == 500
    call = mgr.get_audit_data()["svc"]["calls"][0]
    assert call["tool"] == "read_it"
    assert call["status"] == 500
    assert call["response_body"] == json.loads(text)


# ── get_audit_data(), reset_service(), reset_all() ───────────────────────────


def test_get_audit_data_uses_urlsplit_port_query_and_calls_dict_shape(
    tmp_path: Path,
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: rss
    port: 9109
  - name: gmail
    port: 9100
""",
    )
    mgr = MockServiceManager(task_yaml, port_offset=50)
    now = 1700000000.0
    mgr._audit_log = [
        {
            "tool": "rss_root",
            "url": "http://[::1]:9159",
            "request": {},
            "response": {"ok": 1},
            "timestamp": now,
        },
        {
            "tool": "rss_query",
            "url": "http://127.0.0.1:9159/rss/feeds?limit=5",
            "request": {"limit": 5},
            "response": {"items": []},
            "timestamp": now,
        },
        {
            "tool": "gmail_send",
            "url": "http://localhost:9150/gmail/send",
            "request": {"to": "a@b.c"},
            "response": {"sent": True},
            "timestamp": now,
        },
    ]

    data = mgr.get_audit_data()
    assert set(data.keys()) == {"rss", "gmail"}
    assert isinstance(data["rss"], dict) and "calls" in data["rss"]
    assert [c["endpoint"] for c in data["rss"]["calls"]] == ["/", "/rss/feeds?limit=5"]
    assert [c["endpoint"] for c in data["gmail"]["calls"]] == ["/gmail/send"]


def test_reset_service_prunes_only_target_and_rejects_unknown(
    tmp_path: Path, monkeypatch
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: rss
    port: 9109
    reset_endpoint: http://127.0.0.1:9109/rss/reset
  - name: gmail
    port: 9100
    reset_endpoint: http://[::1]:9100/gmail/reset
""",
    )
    mgr = MockServiceManager(task_yaml, port_offset=50)
    now = time.time()
    mgr._audit_log = [
        {"tool": "t1", "url": "http://127.0.0.1:9159/rss/feeds", "request": {}, "response": {}, "timestamp": now},
        {"tool": "t2", "url": "http://[::1]:9150/gmail/send", "request": {}, "response": {}, "timestamp": now},
    ]
    posted: list[tuple[str, dict | None]] = []
    monkeypatch.setattr(
        mcp_mock_services.httpx,
        "post",
        lambda url, json=None, timeout=None, trust_env=None: (posted.append((url, json)), MagicMock(status_code=200))[1],
    )

    assert mgr.reset_service("does-not-exist") is False
    assert len(mgr.audit_log) == 2
    assert posted == []

    assert mgr.reset_service("rss") is True
    assert posted == [("http://127.0.0.1:9159/rss/reset", {})]
    assert [e["tool"] for e in mgr.audit_log] == ["t2"]

    posted.clear()
    mgr.reset_all()
    assert mgr.audit_log == []
    assert posted == [
        ("http://127.0.0.1:9159/rss/reset", {}),
        ("http://[::1]:9150/gmail/reset", {}),
    ]


# ── AuditHTTPServer & main() ─────────────────────────────────────────────────


def test_audit_http_server_routes_and_clean_stop(tmp_path: Path, monkeypatch) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
services:
  - name: rss
    port: 9109
    reset_endpoint: http://localhost:9109/rss/reset
  - name: gmail
    port: 9100
    reset_endpoint: http://localhost:9100/gmail/reset
""",
    )
    mgr = MockServiceManager(task_yaml, port_offset=50)
    now = 1700000000.0
    mgr._audit_log = [
        {"tool": "rss_list", "url": "http://localhost:9159/rss/list", "request": {}, "response": {"ok": 1}, "timestamp": now},
        {"tool": "gmail_list", "url": "http://localhost:9150/gmail/list", "request": {}, "response": {"ok": 2}, "timestamp": now},
    ]
    reset_posts: list[str] = []
    monkeypatch.setattr(
        mcp_mock_services.httpx,
        "post",
        lambda url, *args, **kwargs: (reset_posts.append(url), MagicMock(status_code=200))[1],
    )

    server = AuditHTTPServer(mgr, port=0)
    server.start()
    try:
        actual_port = server.server.server_address[1]
        base = f"http://127.0.0.1:{actual_port}"

        with httpx.Client(timeout=5, trust_env=False) as client:
            assert client.get(f"{base}/health").json() == {"status": "ok"}

            all_audit = client.get(f"{base}/audit").json()
            assert len(all_audit["rss"]["calls"]) == 1
            assert len(all_audit["gmail"]["calls"]) == 1

            assert client.get(f"{base}/rss/audit").json()["calls"][0]["endpoint"] == "/rss/list"
            assert client.get(f"{base}/missing/audit").json() == {"calls": []}

            # Unknown service reset returns 404 and preserves audit log
            r_unknown = client.post(f"{base}/unknown/reset")
            assert r_unknown.status_code == 404
            assert len(mgr.audit_log) == 2

            # Known service reset clears only rss and shifts reset_endpoint
            r_rss = client.post(f"{base}/rss/reset")
            assert r_rss.status_code == 200
            assert reset_posts == ["http://localhost:9159/rss/reset"]
            assert client.get(f"{base}/rss/audit").json() == {"calls": []}
            assert len(client.get(f"{base}/gmail/audit").json()["calls"]) == 1
    finally:
        thread_ref = server.thread
        server.stop()

    assert server.server is None
    assert thread_ref is not None and not thread_ref.is_alive()


def test_main_cleans_up_services_and_audit_server_on_import_error(
    tmp_path: Path, monkeypatch
) -> None:
    task_yaml = _write_yaml(
        tmp_path,
        """
task_id: T-cleanup
services: []
tools: []
""",
    )
    events: list[str] = []

    class FakeManager:
        def __init__(self, path, port_offset=0):
            self.task = {"task_id": "T-cleanup"}
            self.services = []
            self.tool_endpoints = []

        def start_all(self):
            events.append("manager.start_all")

        def stop_all(self):
            events.append("manager.stop_all")

    class FakeAuditServer:
        def __init__(self, manager, port=17090):
            self.manager = manager
            self.port = port

        def start(self):
            events.append("audit.start")

        def stop(self):
            events.append("audit.stop")

    real_import = builtins.__import__

    def failing_import(name, *args, **kwargs):
        if name == "mcp.server.fastmcp":
            raise ImportError("simulated missing fastmcp")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(mcp_mock_services, "MockServiceManager", FakeManager)
    monkeypatch.setattr(mcp_mock_services, "AuditHTTPServer", FakeAuditServer)
    monkeypatch.setattr(builtins, "__import__", failing_import)
    monkeypatch.setattr(
        mcp_mock_services.sys,
        "argv",
        ["mcp_mock_services.py", "--task-yaml", str(task_yaml)],
    )

    with pytest.raises(ImportError, match="simulated missing fastmcp"):
        mcp_mock_services.main()

    assert events == [
        "manager.start_all",
        "audit.start",
        "audit.stop",
        "manager.stop_all",
    ]
