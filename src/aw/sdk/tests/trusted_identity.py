"""Exercise trusted Provider identity over the actual management and SDK sockets."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from direct_contract import exchange, FIXTURE

VERSION = "aw-provider/v1alpha2"
PROVIDER = Path(__file__).parent / "fixtures" / "identity-provider.py"


def call(endpoint, identity, method, **fields):
    response = exchange(endpoint, identity, {"method": method, **fields})
    assert response["error"] is None, response
    return response["result"]


def rejection(endpoint, identity, code, method, **fields):
    response = exchange(endpoint, identity, {"method": method, **fields})
    assert response["error"] == code, response


def document(directory):
    return {
        "apiVersion": "aw/v1alpha1", "kind": "AWConfiguration",
        "metadata": {"name": "identity-test"},
        "spec": {
            "daemon": {"startup": "external", "endpoint": "auto", "state_dir": "auto"},
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": 5000},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "agents": {
                "app": {"adapter": "qoder-sdk", "argv": ["/bin/true"]},
                "native": {"adapter": "qoder", "argv": ["/bin/true"]},
            },
            "providers": {
                name: {
                    "protocol": VERSION, "config": {}, "timeout_ms": 2000, "max_output_bytes": 65536,
                    "transport": {"type": "stdio", "location": "agent",
                                  "argv": [sys.executable, str(PROVIDER), name, str(directory / "calls")]},
                }
                for name in ("provider-a", "provider-b", "legacy-reply", "legacy-exit")
            },
            "events": {"tool.before": {"enabled": True, "required": True, "steps": [{
                "id": "observe", "provider": "provider-a", "operation": "record",
                "effects": ["observe"], "on_error": "report",
            }]}},
        },
    }


@contextmanager
def service(binary, directory, config):
    path = directory / "config.json"
    path.write_text(json.dumps(config))
    state = directory / "state"
    control, semantic = state / "aw.sock", state / "io.sock"
    with (directory / "service.log").open("w+b") as log:
        child = subprocess.Popen(
            [binary, "service", "serve", "--config", str(path), "--state-dir", str(state)],
            stdout=log, stderr=log,
        )
        try:
            limit = time.monotonic() + 8
            while not semantic.exists():
                if child.poll() is not None or time.monotonic() >= limit:
                    raise RuntimeError((directory / "service.log").read_text())
                time.sleep(0.01)
            identity = exchange(control, None, {"method": "status"})["identity"]
            yield control, semantic, identity
            call(control, identity, "stop")
            assert child.wait(timeout=8) == 0
            assert not semantic.exists() and not control.exists()
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)


def registration(directory):
    ticks = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
    return {
        "action": "register_sdk", "sdk_version": FIXTURE["sdk_protocol"], "availability": "required",
        "key": {"request_id": "same-request", "owner": {"pid": os.getpid(), "start_ticks": ticks}},
        "target": "app",
        "capabilities": {"adapter": "qoder-sdk", "version": "public-hooks/v1",
                         "entrypoint": "sdk-worker", "events": {"tool.before": ["observe"]}},
        "cwd": str(directory), "environment": {},
    }


@contextmanager
def task(socket, identity, directory, ready=lambda _: None):
    prepared = call(socket, identity, "registration", command=registration(directory))
    assert prepared["state"] == "pending_ready"
    handle = prepared["handle"]
    call(socket, identity, "registration", command={
        "action": "ready", "handle": handle, "policy_revision": prepared["policy_revision"],
    })
    ready(handle)
    scope = call(socket, identity, "open_scope", pid=os.getpid(), cwd=str(directory),
                 environment={}, parent_id=handle["binding"]["instance_id"])
    scope_id = scope["instance_id"]
    try:
        call(socket, identity, "scope_policy", instance_id=scope_id)
        call(socket, identity, "acknowledge_scope", instance_id=scope_id)
        yield scope_id, handle["binding"]["instance_id"]
    finally:
        call(socket, identity, "release_instance", instance_id=scope_id)
        released = call(socket, identity, "registration", command={"action": "release", "handle": handle})
        assert released["state"] == "released"


def callback(directory, scope_id):
    native = dict(FIXTURE["native_before"], cwd=str(directory), session_id="shared-session",
                  tool_use_id="same-call")
    return {"instance_id": scope_id, "event": "tool.before", "step_id": "observe",
            "native_input": native, "close": False}

@contextmanager
def controller(binary, management, semantic, identity, directory):
    key = dict(registration(directory)["key"], request_id="cooperative")

    def poll():
        return call(semantic, identity, "sdk_control", command={
            "action": "poll", "key": key, "target": "app",
            "availability": "required", "handle": None,
        })

    application = poll()["application_id"]
    try:
        with subprocess.Popen([
            binary, "connect", "--socket", str(management), "--sdk-pid", str(os.getpid()),
            "--timeout-ms", "7000",
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as cli:
            try:
                limit = time.monotonic() + 5
                while not (pending := poll()["request"]):
                    assert cli.poll() is None and time.monotonic() < limit
                    time.sleep(0.01)
                assert pending["intent"] == "attach"

                def confirm(handle):
                    reply = call(semantic, identity, "sdk_control", command={
                        "action": "acknowledge", "key": key, "request_id": pending["request_id"],
                        "error": None, "handle": handle,
                    })
                    assert reply["state"] == "completed"
                    stdout, stderr = cli.communicate(timeout=8)
                    assert cli.returncode == 0, stderr.decode()
                    assert json.loads(stdout)["application_id"] == application

                yield confirm
            finally:
                if cli.poll() is None:
                    cli.kill()
                    cli.wait(timeout=5)
    finally:
        call(semantic, identity, "sdk_control", command={"action": "withdraw", "key": key})


def attack_peer(socket, directory, foreign_scope):
    identity = exchange(socket, None, {"method": "status"})["identity"]
    rejection(socket, identity, "registration_peer_mismatch", "sdk_callback",
              **callback(directory, foreign_scope))


def other_peer(socket, directory, foreign_scope):
    identity = exchange(socket, None, {"method": "status"})["identity"]
    with task(socket, identity, directory) as (scope, _):
        # A direct child is a legitimate CLI transport. Use its child to test a
        # non-direct callback rather than relying on the trusted proxy path.
        subprocess.run([sys.executable, "-B", __file__, "--attack", str(socket),
                        str(directory), foreign_scope], check=True, timeout=18)
        assert call(socket, identity, "sdk_callback", **callback(directory, scope)) == FIXTURE["neutral_callback"]


def worker_scope(socket, directory, parent, target=None):
    identity = exchange(socket, None, {"method": "status"})["identity"]
    worker = os.getpid() if target is None else int(target)
    scope = call(socket, identity, "open_scope", pid=worker, cwd=str(directory),
                 environment={}, parent_id=parent)["instance_id"]
    call(socket, identity, "scope_policy", instance_id=scope)
    call(socket, identity, "acknowledge_scope", instance_id=scope)
    call(socket, identity, "release_instance", instance_id=scope)


def worker_tree(socket, directory, parent, mode):
    if mode == "direct":
        worker_scope(socket, directory, parent)
        return
    # A grandchild covers both deeper descendants and a Worker's direct CLI child.
    target = str(os.getpid()) if mode == "cli" else ""
    subprocess.run([sys.executable, "-B", __file__, "--worker", str(socket), str(directory),
                    parent, target], check=True, timeout=18)


def invoke(socket, identity, directory, multiple_peers, ready=lambda _: None):
    status = call(socket, identity, "status")
    assert status["sdk_protocol"] == FIXTURE["sdk_protocol"]
    assert "instances" not in status and "pid" not in status and "audit_healthy" not in status
    for method, fields in [
        ("stop", {}), ("recent_executions", {}), ("audit", {"key": "test"}),
        ("sdk_control", {"command": {"action": "list"}}),
        ("sdk_control", {"command": {"action": "request", "application_id": "test",
                                     "request_id": "test", "intent": "attach", "timeout_ms": 500}}),
        ("update_policy", {"instance_id": "none", "expected_revision": "none", "config": "{}"}),
        ("own_instance", {"instance_id": "none", "pid": os.getpid()}),
        ("start_managed", {"instance_id": "none", "pid": os.getpid()}),
        ("bind", {key: registration(directory)[key] for key in ("target", "capabilities", "cwd", "environment")}),
    ]:
        rejection(socket, identity, "management_endpoint_required", method, **fields)
    rejection(socket, identity, "management_endpoint_required", "registration",
              command=dict(registration(directory), config="{}"))
    with task(socket, identity, directory, ready) as (scope, instance):
        rejection(socket, identity, "management_endpoint_required", "release_instance", instance_id=instance)
        forged = callback(directory, scope)
        forged["native_input"]["identity"] = {
            "instance": {"instance_id": "forged", "provenance": "platform_confirmed"},
        }
        rejection(socket, identity, "sdk_input_invalid", "sdk_callback", **forged)
        forged["native_input"].pop("identity")
        forged["native_input"]["managed_target"] = {"kind": "linux_process", "reference": {"pid": 1}}
        rejection(socket, identity, "sdk_input_invalid", "sdk_callback", **forged)
        forged["native_input"].pop("managed_target")
        forged["native_input"]["instance_id"] = instance
        rejection(socket, identity, "sdk_input_invalid", "sdk_callback", **forged)
        assert call(socket, identity, "sdk_callback", **callback(directory, scope)) == FIXTURE["neutral_callback"]
        assert call(socket, identity, "sdk_callback", **dict(forged, close=True)) == FIXTURE["neutral_callback"]
        if multiple_peers:
            subprocess.run([sys.executable, "-B", __file__, "--peer", str(socket), str(directory), scope],
                           check=True, timeout=18)
        for mode in ("direct", "deep", "cli"):
            subprocess.run([sys.executable, "-B", __file__, "--worker-tree", str(socket),
                            str(directory), instance, mode], check=True, timeout=18)
        return instance


def native_factory(management, semantic, identity, directory):
    command = registration(directory)
    command["key"]["request_id"] = "native-factory"
    for field in ("sdk_version", "availability"):
        command.pop(field)
    command.update(action="register_native", target="native", capabilities={
        "adapter": "qoder", "version": "1.1.108", "entrypoint": "print",
        "events": {"tool.before": ["observe", "block"]},
    })
    prepared = call(management, identity, "registration", command=command)
    root = prepared["handle"]["binding"]["instance_id"]
    call(management, identity, "enable_reload", instance_id=root)
    subprocess.run([sys.executable, "-B", __file__, "--native-factory", str(semantic),
                    str(directory), json.dumps(prepared["handle"]),
                    prepared["policy_revision"]], check=True, timeout=18)


def native_factory_child(socket, directory, handle, revision):
    identity = exchange(socket, None, {"method": "status"})["identity"]
    key = handle["key"]
    root = handle["binding"]["instance_id"]
    owner = key["owner"]["pid"]
    assert call(socket, identity, "registration", command={"action": "query", "key": key})["handle"] == handle
    call(socket, identity, "registration", command={
        "action": "ready", "handle": handle, "policy_revision": revision,
    })
    call(socket, identity, "associate_process", instance_id=root, pid=owner)
    call(socket, identity, "start_observation", instance_id=root)
    call(socket, identity, "report_run", instance_id=root, outcome={"state": "started", "pid": owner})
    call(socket, identity, "bridge_lifecycle", instance_id=root, pid=owner,
         phase="ready", key="")
    assert call(socket, identity, "registration", command={
        "action": "release", "handle": handle,
    })["state"] == "released"


def check_calls(directory, selected, instance, count, revision):
    rows = [json.loads(line) for line in (directory / "calls").read_text().splitlines()]
    assert len(rows) == count, rows
    scopes, instances, startups, sessions = set(), set(), set(), set()
    for row in rows:
        assert row["provider"] == selected
        request = row["request"]
        assert request["api_version"] == VERSION
        identity = request["identity"]
        configuration, agent = identity["configuration"], identity["instance"]
        session, invocation = identity["session"], identity["invocation"]
        assert configuration == {"config_revision": revision, "deployment_id": None,
                                 "provenance": "platform_confirmed"}
        assert agent["target"] == "app" and agent["provenance"] == "peer_verified"
        if selected == "provider-b":
            assert agent["managed_target"] == {
                "kind": "linux_process", "provenance": "peer_verified",
                "reference": {
                    "pid": os.getpid(),
                    "start_ticks": int(registration(directory)["key"]["owner"]["start_ticks"]),
                    "pid_namespace": os.readlink("/proc/self/ns/pid"),
                    "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                },
            }
        else:
            assert agent["managed_target"] is None
        assert session["native_session_id"] == "shared-session" and session["provenance"] == "application_reported"
        assert session["instance_id"] == agent["instance_id"]
        assert invocation["call_id"] == "same-call" and invocation["tool_name"] == "bash"
        assert invocation["input_sha256"] == digest(request["event"]["tool"]["input"])
        assert invocation["provenance"] == "application_reported"
        assert request["input_digest"] == "sha256:" + digest({
            key: value for key, value in request.items() if key != "input_digest"
        })
        scopes.add(invocation["task_id"])
        instances.add(agent["instance_id"])
        startups.add(agent["startup_generation"])
        sessions.add(session["binding_generation"])
    assert instance in instances
    assert all(len(ids) == count and None not in ids for ids in (scopes, instances, startups, sessions))


def digest(value):
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def run(binary):
    with tempfile.TemporaryDirectory(prefix="aw-trusted-identity-") as temporary:
        directory = Path(temporary)
        config = document(directory)
        providers = config["spec"]["providers"]
        providers["provider-a"]["config"]["include_process_identity"] = True
        providers["provider-b"]["include_process_identity"] = True
        step = config["spec"]["events"]["tool.before"]["steps"][0]
        for provider, count in (("provider-a", 2), ("provider-b", 1), ("legacy-reply", 0), ("legacy-exit", 0)):
            step["provider"] = provider
            with service(binary, directory, config) as (management, semantic, identity):
                if count:
                    if count > 1:
                        instance = invoke(semantic, identity, directory, multiple_peers=True)
                    else:
                        with controller(binary, management, semantic, identity, directory) as confirm:
                            instance = invoke(semantic, identity, directory, multiple_peers=False, ready=confirm)
                    check_calls(directory, provider, instance, count, identity["config_revision"])
                    native_factory(management, semantic, identity, directory)
                    (directory / "calls").unlink()
                else:
                    command = registration(directory)
                    rejection(semantic, identity, "provider_protocol_version_mismatch",
                              "registration", command=command)
                    response = call(semantic, identity, "registration",
                                    command={"action": "query", "key": command["key"]})
                    assert response["state"] == "failed", response
                    assert response["error"] == "provider_protocol_version_mismatch", response
                    assert not (directory / "calls").exists()
        print(json.dumps({"status": "passed"}))


if __name__ == "__main__":
    if sys.argv[1] == "--peer":
        other_peer(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
    elif sys.argv[1] == "--attack":
        attack_peer(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
    elif sys.argv[1] == "--worker-tree":
        worker_tree(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], sys.argv[5])
    elif sys.argv[1] == "--worker":
        worker_scope(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], sys.argv[5] or None)
    elif sys.argv[1] == "--native-factory":
        native_factory_child(Path(sys.argv[2]), Path(sys.argv[3]), json.loads(sys.argv[4]), sys.argv[5])
    else:
        run(str(Path(sys.argv[1]).resolve()))
