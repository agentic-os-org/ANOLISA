"""Exercise the single-use exec profile on foreground OpenClaw 2026.9.6 Gateways."""
import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures/openclaw"
AW = HERE.parents[2]


def write(path, value):
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")


def wait_for(predicate, process, seconds=45):
    deadline = time.monotonic() + seconds
    while not predicate():
        if process.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError("foreground process stopped or missed its readiness deadline")
        time.sleep(0.05)


def stop(process):
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)


def model_for(workspace, sessions, inputs, completions):
    class Model(BaseHTTPRequestHandler):
        def log_message(self, _format, *_args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = request["messages"]
            label = next(label for label in sessions if any(
                label in str(msg["content"]) for msg in messages if msg["role"] == "user"
            ))
            if any(msg["role"] == "tool" for msg in messages):
                if label == "HOSTPROMPT":
                    assert any("user-denied" in str(m["content"]) for m in messages if m["role"] == "tool")
                completions.add(label)
                deltas = [({"role": "assistant", "content": "Done"}, None), ({}, "stop")]
            else:
                command = ("/usr/bin/touch " if label in {"HOSTPROMPT", "HOSTDRIFT"} else "pwd >> ") + str(workspace / label)
                raw = '{ "command" : ' + json.dumps(command)
                if label == "ALLOW":
                    raw += ', "timeoutSeconds":1.0e1'
                if label in {"DRIFT", "HOSTDRIFT"}:
                    raw += ', "workdir":' + json.dumps(str(workspace / "swap"))
                if label == "LOSSY":
                    raw += ', "timeoutSeconds":1.0000000000000001'
                if label == "INTEGER":
                    raw += ', "timeoutSeconds":9007199254740993'
                if label == "MISSING":
                    raw += ', "workdir":' + json.dumps(str(workspace / "absent"))
                raw += " }"
                inputs[label] = raw
                mid = len(raw) // 2
                first = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": "samecall", "type": "function",
                    "function": {"name": "exec", "arguments": raw[:mid]},
                }]}
                last = {"tool_calls": [{"index": 0, "function": {"arguments": raw[mid:]}}]}
                deltas = [(first, None), (last, None), ({}, "tool_calls")]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for value, reason in deltas:
                chunk = {"id": "fixture", "object": "chat.completion.chunk", "created": 1,
                         "model": "model", "choices": [{"index": 0, "delta": value, "finish_reason": reason}]}
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
    return Model


def verify(args, root, output, mode):
    for sub in ("home", "profile", "workspace", "fixture-plugin"):
        (root / sub).mkdir()
    workspace = root / "workspace"
    (workspace / "swap").mkdir()
    app_plugin = root / "fixture-plugin"
    shutil.copyfile(FIXTURES / "approval-plugin.mjs", app_plugin / "index.mjs")
    write(app_plugin / "package.json", {"name": "approval-fixture", "version": "1.0.0",
          "type": "module", "openclaw": {"extensions": ["./index.mjs"]}})
    write(app_plugin / "openclaw.plugin.json", {"id": "approval-fixture", "name": "Fixture",
          "activation": {"onStartup": True}, "configSchema": {"type": "object", "properties": {}}})
    plugin = subprocess.check_output([args.node, "--input-type=module", "-e",
        "console.log((await import(process.argv[1])).openClawApprovalPluginDirectory)",
        (args.sdk / "index.mjs").as_uri()], text=True, timeout=10).strip()
    installed = json.loads((args.package / "package.json").read_text())
    assert installed["version"] == "2026.9.6"
    labels = {"relay": ["RELAY"], "deny": ["HOSTDENY"], "ask": ["HOSTPROMPT", "HOSTDRIFT"]}.get(mode) or [
        "ALLOW", "REJECT", "CANCEL", "EXPIRE", "LOSSY", "INTEGER", "MISSING", "VETO", "PROMPT", "CHANGED", "DRIFT"
    ]
    sessions = {label: str(uuid.uuid4()) for label in labels}
    inputs, completions = {}, set()
    model = ThreadingHTTPServer(("127.0.0.1", 0), model_for(workspace, sessions, inputs, completions))
    thread = threading.Thread(target=model.serve_forever, daemon=True)
    thread.start()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    entry = args.package / "openclaw.mjs"
    command = [str(args.node), str(entry), "gateway", "run", "--bind", "loopback",
               "--port", str(port), "--tailscale", "off"]
    config, native = root / "aw.json", root / "native.json"
    state = root / "state"
    write(config, {"apiVersion": "aw/v1alpha1", "kind": "AWConfiguration", "metadata": {"name": "exec-approval"},
        "spec": {"daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(state)},
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": 5000},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "agents": {"openclaw": {"adapter": "openclaw", "argv": command}},
            "providers": {"policy": {"protocol": "aw-provider/v1alpha1",
                "transport": {"type": "stdio", "location": "agent", "argv": [
                    sys.executable, str(FIXTURES / "action.py"), "--root", str(root), "--label", "policy",
                    "--behavior", "approval"]}, "timeout_ms": 1000, "max_output_bytes": 65536, "config": {}}},
            "events": {"tool.before": {"enabled": True, "match": {"tools": ["native:openclaw:exec"]},
                "approval_timeout_ms": 3500, "steps": [{"id": "confirm", "provider": "policy",
                    "operation": "confirm", "effects": ["ask"], "on_error": "block"}]}}}})
    write(native, {"logging": {"file": str(output / "runtime.log")}, "update": {"checkOnStart": False},
        "agents": {"defaults": {"workspace": str(workspace), "skipBootstrap": True,
                               "model": {"primary": "fixture/model"}}},
        "models": {"mode": "merge", "providers": {"fixture": {
            "baseUrl": f"http://127.0.0.1:{model.server_port}/v1", "apiKey": "local-test",
            "api": "openai-completions", "models": [{"id": "model", "name": "model", "input": ["text"],
                                                    "contextWindow": 131072, "maxTokens": 512}]}}},
        "gateway": {"mode": "local", "bind": "loopback", "port": port,
                    "auth": {"mode": "token", "token": uuid.uuid4().hex}, "controlUi": {"enabled": False}},
        "tools": {"allow": ["exec"], "exec": {"mode": "full" if mode == "relay" else mode}},
        "cron": {"enabled": False}, "skills": {"load": {"watch": False}},
        "plugins": {"allow": ["aw-native-hooks", "approval-fixture"], "load": {"paths": [plugin, str(app_plugin)]},
                    "entries": {"aw-native-hooks": {"enabled": True}, "approval-fixture": {"enabled": True}}}})
    env = {"PATH": str(args.node.parent) + ":/usr/bin:/bin", "HOME": str(root / "home"),
           "OPENCLAW_HOME": str(root / "home"), "OPENCLAW_STATE_DIR": str(root / "profile"),
           "OPENCLAW_CONFIG_PATH": str(native), "OPENCLAW_SKIP_CHANNELS": "1", "OPENCLAW_NO_RESPAWN": "1",
           "NODE_DISABLE_COMPILE_CACHE": "1", "AW_APPROVAL_FIXTURE": str(root),
           "AW_APPROVAL_FIXTURE_NATIVE": str(args.package),
           "AW_APPROVAL_FIXTURE_BINARY": str(args.aw), "AW_APPROVAL_FIXTURE_SDK": str(args.sdk)}
    if mode == "relay":
        env["OPENCLAW_SERVICE_MARKER"] = "fixture"
    processes = []

    def start(name, argv):
        with (output / (name + ".log")).open("wb") as log:
            process = subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        processes.append(process)
        return process

    def turn(label):
        session = sessions[label]
        client = start(label, [args.node, entry, "agent", "--session-id", session, "--thinking", "off",
                              "--timeout", "30", "--json", "--message", label])
        assert client.wait(timeout=40) == 0, label

    try:
        daemon = start("service", [args.aw, "service", "serve", "--config", config, "--state-dir", state])
        wait_for(lambda: (state / "aw.sock").is_socket(), daemon)
        gateway = start("gateway", [command[0], "--import", FIXTURES / "approval-presenter.mjs", *command[1:]])
        wait_for(lambda: "AW approval fixture ready" in (output / "gateway.log").read_text(), gateway)
        if mode != "full":
            for label in labels:
                turn(label)
        else:
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(turn, ["ALLOW", "REJECT"]))
            for label in labels[2:]:
                turn(label)
        assert set(inputs) == completions == set(sessions)
        requests = [json.loads(line) for line in (root / "requests.jsonl").read_text().splitlines()]
        assert len({r["requestId"] for r in requests}) == len(requests)
        receipts = {}
        for label, session in sessions.items():
            rows = [r for r in requests if r["sessionId"] == session]
            assert len(rows) == int(label not in {"LOSSY", "INTEGER", "MISSING"}), label
            if rows:
                call = rows[0]["toolCall"]
                cwd = workspace / "swap" if label in {"DRIFT", "HOSTDRIFT"} else workspace
                assert call["rawInputJson"] == inputs[label] and call["cwd"] == str(cwd), label
                if label in {"DRIFT", "HOSTDRIFT"}:
                    assert (workspace / "swap-original").is_dir()
                    assert "OpenClaw approved exec directory changed" in (output / "runtime.log").read_text()
                assert call["toolCallId"] == "samecall" and call["name"] == "exec", label
            marker = workspace / label
            assert marker.exists() == (label == "ALLOW"), label
            lines = marker.read_text().splitlines() if marker.exists() else []
            assert lines == ([str(workspace)] if label == "ALLOW" else []), label
            receipts[label] = {"prompts": len(rows), "executions": len(lines)}
        if mode == "relay":
            assert "OpenClaw approval requires a direct shell launcher" in (output / "runtime.log").read_text()
        elif mode == "deny":
            assert "exec denied" in (output / "gateway.log").read_text()
        elif mode == "ask":
            for decision in ("deny", "allow-once"):
                wait_for(lambda: (root / f"native-{decision}.json").exists(), gateway, 8)
        else:
            assert json.loads((root / "duplicate.json").read_text()) == {"rejected": True}
            decisions = (root / "native-decisions.jsonl").read_text().splitlines()
            assert len(decisions) == 1 and json.loads(decisions[0]) in {"deny", "cancelled", "timeout"}
            assert "Plugin approval unavailable" in (output / "gateway.log").read_text()
        stop(gateway)
        status = subprocess.check_output([args.aw, "service", "status", "--config", config], env=env, cwd=root, timeout=10)
        state_report = json.loads(status)["result"]
        assert state_report["bindings"] == state_report["events"] == 0
    finally:
        for process in reversed(processes):
            stop(process)
        model.shutdown()
        model.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive() and not (state / "aw.sock").exists()
        for proc in processes:
            assert not Path("/proc", str(proc.pid)).exists()
            try:
                os.killpg(proc.pid, 0)
            except ProcessLookupError:
                continue
            os.killpg(proc.pid, signal.SIGKILL)
            raise AssertionError("an owned process group survived teardown")
        for number in (port, model.server_port):
            with socket.socket() as probe:
                assert probe.connect_ex(("127.0.0.1", number)) != 0
    return receipts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--node", type=Path, default=Path(shutil.which("node") or "node"))
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--aw", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sdk", type=Path, default=AW / "sdk/typescript-adapters/openclaw/src")
    args = parser.parse_args()
    os.umask(0o077)
    args.sdk = args.sdk.resolve()
    results = {}
    for name, mode in [("policy", "full"), ("host-deny", "deny"), ("host-approval", "ask"), ("service-relay", "relay")]:
        output = args.output.resolve() / name
        output.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="aw-oc-approval-") as runtime:
            results.update(verify(args, Path(runtime), output, mode))
    write(args.output / "result.json", {"version": "2026.9.6", "calls": results, "duplicate_rejected": True,
          "concurrent_sessions": 2, "cleanup": True})


if __name__ == "__main__":
    main()
