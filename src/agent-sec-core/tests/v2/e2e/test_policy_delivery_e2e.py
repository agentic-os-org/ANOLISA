"""Real CLI/daemon delivery to an HTTP mock at the default AgentSight address.

Run in the isolated root E2E environment with port 7396 available. This exercises
the production Client and SQLite repository, not AgentSight or kernel enforcement.
"""

import json
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from queue import Queue
from typing import Any

import pytest

from tests.v2.automatic import file_rule, wait_scope, withdraw
from tests.v2.e2e.conftest import DaemonHandle

_V2 = Path(__file__).resolve().parents[3] / "v2"
_WIRE_FIXTURES = _V2 / "fixtures/clients/agentsight/file-deletion"
_TOKEN_PATH = Path("/var/log/sysak/.agentsight/.dashboard_token")
_BINDINGS_PATH = "/api/enforcement/bindings"


def _fixture(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


@pytest.fixture
def agentsight_mock() -> Iterator[Queue]:
    """Capture real requests; never replace or expose existing host credentials."""
    requests: Queue = Queue()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *args: Any) -> None:
            pass

        def _reply(self, status: int, body: dict[str, Any] | None = None) -> None:
            payload = json.dumps(body).encode() if body is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _authorized(self) -> bool:
            # Observe authentication without reading or recording the token value.
            if self.headers.get("Authorization", "").startswith("Bearer "):
                return True
            self._reply(401)
            return False

        def do_GET(self) -> None:
            requests.put(("GET", self.path, None))
            if self._authorized():
                if self.path == "/api/enforcement/health":
                    health = _fixture(_WIRE_FIXTURES / "health.response.json")
                    health["capabilities"].update(
                        static_mount_topology=True, file_read_protection=True
                    )
                    self._reply(200, health)
                else:
                    self._reply(404)

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.put(("POST", self.path, body))
            if self._authorized():
                if self.path == _BINDINGS_PATH:
                    response = _fixture(_WIRE_FIXTURES / "apply.response.json")
                    response["request"] = body
                    self._reply(200, response)
                else:
                    self._reply(404)

        def do_DELETE(self) -> None:
            requests.put(("DELETE", self.path, None))
            if self._authorized():
                self._reply(204 if self.path.startswith(f"{_BINDINGS_PATH}/") else 404)

    # Bind first: an existing AgentSight must never be used as this test's target.
    with HTTPServer(("127.0.0.1", 7396), Handler) as server:
        _TOKEN_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        created_token = False
        try:
            try:
                descriptor = os.open(
                    _TOKEN_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
            except FileExistsError:
                pass
            else:
                created_token = True
                with os.fdopen(descriptor, "w") as token:
                    token.write("policy-delivery-e2e")
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                yield requests
            finally:
                server.shutdown()
                worker.join(timeout=5)
                assert not worker.is_alive(), "AgentSight mock did not stop"
        finally:
            if created_token:
                _TOKEN_PATH.unlink()


def _wait_for(
    read: Callable[[float], dict[str, Any]], ready: Callable[[dict[str, Any]], bool]
) -> dict[str, Any]:
    deadline = time.monotonic() + 30
    actual = None
    while (remaining := deadline - time.monotonic()) > 0:
        actual = read(remaining)
        if ready(actual) and time.monotonic() <= deadline:
            return actual
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    pytest.fail(f"Policy lifecycle did not converge within 30s: last_state={actual}")


@pytest.mark.parametrize("process_name", ["cosh", "cosh-shell"])
def test_discovered_binding_delivers_saved_revision_and_cleans_up(
    process_name: str,
    tmp_path: Path,
    agentsight_mock: Queue,
    start_daemon: Callable,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = tmp_path / "policy-data"
    monkeypatch.setenv("AGENT_SEC_DATA_DIR", str(data))
    daemon: DaemonHandle = start_daemon()
    template_file = tmp_path / "policy.cedar"
    template_file.write_text(file_rule("/old-policy"))
    original = daemon.request(
        "policy", "create", "--name", "delivery", "--file", str(template_file)
    )
    policy_id = original["policyId"]
    scope = wait_scope(daemon.request, original, process_name=process_name)
    assert daemon.request("binding", "list")["total"] == 0
    template_file.write_text(file_rule("/new-policy"))
    updated = daemon.request(
        "policy",
        "update",
        "--policy-id",
        policy_id,
        "--name",
        "delivery",
        "--file",
        str(template_file),
    )
    assert updated["revision"] == 2
    current = wait_scope(daemon.request, updated, process_name=process_name)
    assert current["scopeId"] == scope["scopeId"]
    executable = tmp_path / process_name
    shutil.copy2("/bin/sleep", executable)
    # The raw launcher keeps the cosh invocation name in argv[0].
    process = subprocess.Popen(["cosh", "60"], executable=str(executable))
    try:
        assert Path(f"/proc/{process.pid}/comm").read_text().strip() == process_name
        stat = Path(f"/proc/{process.pid}/stat").read_text()
        identity = {
            "bootId": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "pidNamespace": os.readlink(f"/proc/{process.pid}/ns/pid"),
            "pid": process.pid,
            "startTime": int(stat.rsplit(")", 1)[1].split()[19]),
        }
        listing = _wait_for(
            lambda timeout: daemon.request("binding", "list", timeout=timeout),
            lambda value: value["total"] == 1
            and value["items"][0]["status"]["phase"] == "READY",
        )
        binding = listing["items"][0]
        fetched = daemon.request(
            "binding", "get", "--binding-id", binding["spec"]["bindingId"]
        )
        assert fetched == binding
        assert fetched["status"] == {
            "phase": "READY",
            "deployments": [
                {
                    "route": "agentsight",
                    "translate": {"state": "SUCCEEDED"},
                    "deploy": {"state": "SUCCEEDED"},
                }
            ],
        }
        spec = binding["spec"]
        assert spec["policy"]["policyId"] == policy_id
        assert spec["policy"]["revision"] == updated["revision"]
        assert spec["scope"] == {
            "scopeId": scope["scopeId"],
            "selector": scope["selector"],
            "process": identity,
        }
        assert spec["bindingRevision"] == 1
        expected = _fixture(_WIRE_FIXTURES / "apply.request.json")
        expected.update(
            binding_id=str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"urn:agentseccore:agentsight-binding:{spec['bindingId']}:revision:1",
                )
            ),
            root_pid=process.pid,
            process_start_time=identity["startTime"],
            policy_id=policy_id,
            policy_revision="2",
        )
        del expected["policy_dsl"]
        expected["file_protection_policy"] = {
            "version": 1,
            "topology_mode": "static_at_apply",
            "targets": [
                {
                    "kind": "exact_file",
                    "path": "/new-policy",
                    "exclusions": [],
                    "protections": {
                        "read": True,
                        "ordinary_write": False,
                        "delete": False,
                    },
                }
            ],
        }
        assert agentsight_mock.get(timeout=2) == (
            "GET",
            "/api/enforcement/health",
            None,
        )
        assert agentsight_mock.get(timeout=2) == ("POST", _BINDINGS_PATH, expected)
        assert agentsight_mock.empty(), "unexpected additional AgentSight request"

        # Read-only inspection confirms this actual daemon used durable storage.
        with closing(
            sqlite3.connect(f"file:{data / 'policy-state.db'}?mode=ro", uri=True)
        ) as db:
            saved = db.execute(
                "SELECT spec_json,phase FROM bindings WHERE binding_id=?",
                (spec["bindingId"],),
            ).fetchone()
            assert saved is not None
            assert (json.loads(saved[0]), saved[1]) == (spec, "READY")

        withdraw(daemon.request, updated)
        _wait_for(
            lambda timeout: daemon.request("binding", "list", timeout=timeout),
            lambda value: value["total"] == 0,
        )
        _wait_for(
            lambda timeout: daemon.request("scope", "list", timeout=timeout),
            lambda value: value["total"] == 0,
        )
        assert agentsight_mock.get(timeout=2) == (
            "DELETE",
            f"{_BINDINGS_PATH}/{expected['binding_id']}",
            None,
        )
        assert agentsight_mock.empty(), "unexpected additional AgentSight request"
        assert (
            process.poll() is None
        ), "Scope deletion should clean up while the target remains alive"
        with closing(
            sqlite3.connect(f"file:{data / 'policy-state.db'}?mode=ro", uri=True)
        ) as db:
            assert db.execute("SELECT count(*) FROM bindings").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM scopes").fetchone() == (0,)
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def test_unsupported_rule_is_saved_but_prevents_partial_http_delivery(
    tmp_path: Path,
    agentsight_mock: Queue,
    start_daemon: Callable,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_SEC_DATA_DIR", str(tmp_path / "policy-data"))
    daemon: DaemonHandle = start_daemon()
    template_file = tmp_path / "unsupported.cedar"
    valid = file_rule("/kept")
    unsupported = file_rule("/unsupported").replace(
        "resource.path ==", 'context.input.program == "/bin/cat" && resource.path =='
    )
    template_file.write_text(valid + unsupported)
    policy = daemon.request(
        "policy", "create", "--name", "unsupported", "--file", str(template_file)
    )
    details = _wait_for(
        lambda timeout: daemon.request(
            "policy",
            "get",
            "--policy-id",
            policy["policyId"],
            "--revision",
            "1",
            timeout=timeout,
        ),
        lambda data: any(
            item["state"] == "failed" for item in data.get("automaticDiagnostics", [])
        ),
    )
    assert any(
        "CEDAR_RULE_" in item["reason"] for item in details["automaticDiagnostics"]
    )
    assert daemon.request("scope", "list")["total"] == 0
    assert daemon.request("binding", "list")["total"] == 0
    assert (
        agentsight_mock.empty()
    ), "a rejected automatic projection must not reach AgentSight"
    withdraw(daemon.request, policy)
