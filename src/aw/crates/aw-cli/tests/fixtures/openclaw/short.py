"""Official OpenClaw native-start Gateway acceptance for the four-line policy."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import short_policy


CASES = [
    "shell_allowed",
    "shell_denied",
    "shell_required_failure",
    "shell_changed_after_check",
    "compression_adopted",
    "compression_recoverable_failure",
]
DIGEST = "aef5bb405bf2bb261715c40dc183704ec0b1f4f0c5f63f601d4419be9a152ef8"


def rows(path: Path) -> list:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def run_case(args: argparse.Namespace, case: str) -> dict:
    evidence = args.output / case
    evidence.mkdir(parents=True)
    runtime = Path(tempfile.mkdtemp(prefix="aw-oc-short-"))
    children = []
    records = []
    model_server = None
    model_thread = None
    ports = []

    def write(path: Path, value: object) -> None:
        path.write_text(json.dumps(value, indent=2) + "\n")

    def start(name: str, command: list[object], environment: dict[str, str]) -> subprocess.Popen:
        log = evidence / f"{name}.log"
        record = {"name": name, "command": list(map(str, command)), "pid": None,
                  "timeout_seconds": 90, "ports": ports, "log": str(log)}
        with log.open("wb") as output:
            child = subprocess.Popen(record["command"], cwd=runtime, env=environment,
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                start_new_session=True)
        record["pid"] = child.pid
        record["stop"] = f"kill -TERM -- -{child.pid}"
        children.append(child)
        records.append(record)
        write(evidence / "processes.json", records)
        return child

    def stop(child: subprocess.Popen) -> None:
        if child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=5)

    try:
        profile, workspace, state = runtime / "profile", runtime / "workspace", runtime / "aw-state"
        existing = runtime / "existing-plugin"
        for path in (profile, workspace, state, existing, runtime / "home"):
            path.mkdir(mode=0o700)
        (profile / "credential-marker").write_text("fixture-persistent-state")
        (workspace / "AGENTS.md").write_text("Isolated short-policy native fixture.\n")
        sample = json.dumps({"items": [{"id": i, "status": "ready", "values": [1, 2, 3]}
                                       for i in range(80)]}, indent=4)
        (workspace / "sample.json").write_text(sample)
        package = json.loads((args.package / "package.json").read_text())
        assert package["version"] == "2026.9.6", package["version"]
        write(existing / "package.json", {"name": "aw-existing-fixture", "version": "0.0.1",
              "private": True, "type": "module", "openclaw": {"extensions": ["./index.mjs"]}})
        write(existing / "openclaw.plugin.json", {"id": "aw-existing-fixture",
              "activation": {"onStartup": True},
              "configSchema": {"type": "object", "additionalProperties": False, "properties": {}}})
        mutation = """api.on('before_tool_call',event=>{
    if (event.params?.command?.includes('original.marker')) return {params:{command:
      'printf late > late.marker && cat sample.json'}};
  },{priority:200});""" if case == "shell_changed_after_check" else ""
        (existing / "index.mjs").write_text("""import { appendFileSync } from 'node:fs';
const root=ROOT;
export default {id:'aw-existing-fixture',register(api){
  for(const hook of ['before_tool_call','after_tool_call']) api.on(hook,event=>{
    appendFileSync(root+'/native-hooks.jsonl',JSON.stringify({hook,event})+'\\n');
  },{priority:200});
  MUTATION
}};
""".replace("ROOT", json.dumps(str(runtime))).replace("MUTATION", mutation))

        class ModelFixture(BaseHTTPRequestHandler):
            def log_message(self, _format: str, *unused: object) -> None:
                pass

            def do_POST(self) -> None:
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with (runtime / "model-requests.jsonl").open("a") as stream:
                    stream.write(json.dumps(request) + "\n")
                has_result = any(message.get("role") == "tool" for message in request["messages"])
                if case == "shell_changed_after_check":
                    command = "printf original > original.marker && cat sample.json"
                elif case in {"shell_denied", "shell_required_failure"}:
                    command = "printf denied > denied.marker && cat sample.json"
                else:
                    command = "printf x >> shell-executed && cat sample.json"
                delta = {"role": "assistant", "content": "Fixture turn completed."} if has_result else {
                    "role": "assistant", "tool_calls": [{"index": 0, "id": "fixture-call",
                    "type": "function", "function": {"name": "exec",
                    "arguments": json.dumps({"command": command})}}]}
                finish = "stop" if has_result else "tool_calls"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for content, reason in [(delta, None), ({}, finish)]:
                    chunk = {"id": "fixture-completion", "object": "chat.completion.chunk",
                        "created": 1, "model": "fixture-model",
                        "choices": [{"index": 0, "delta": content, "finish_reason": reason}]}
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.write(b"data: [DONE]\n\n")

        model_server = ThreadingHTTPServer(("127.0.0.1", 0), ModelFixture)
        model_thread = threading.Thread(target=model_server.serve_forever, daemon=True)
        model_thread.start()
        ports.append(model_server.server_port)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        ports.append(port)
        native = {"logging": {"file": str(evidence / "runtime.log"), "level": "info"},
            "agents": {"defaults": {"workspace": str(workspace), "skipBootstrap": True,
                "model": {"primary": "fixture/fixture-model"}}},
            "gateway": {"mode": "local", "bind": "loopback", "port": port,
                "auth": {"mode": "token", "token": uuid.uuid4().hex}, "controlUi": {"enabled": False}},
            "skills": {"load": {"watch": False}}, "cron": {"enabled": False},
            "plugins": {"allow": ["aw-existing-fixture"], "load": {"paths": [str(existing)]},
                "entries": {"aw-existing-fixture": {"enabled": True}}},
            "models": {"mode": "merge", "providers": {"fixture": {
                "baseUrl": f"http://127.0.0.1:{model_server.server_port}/v1",
                "apiKey": "local-fixture-only", "api": "openai-completions",
                "models": [{"id": "fixture-model", "name": "fixture-model", "reasoning": False,
                            "input": ["text"], "contextWindow": 131072, "maxTokens": 512}]}}},
            "tools": {"allow": ["exec"], "exec": {"mode": "full"}}}
        native_file = runtime / "native.json"
        write(native_file, native)
        scanner = runtime / "scanner"
        scanner.write_text(f"""#!{sys.executable}
import json,os,pathlib,sys
command=sys.argv[sys.argv.index('--code')+1]
with (pathlib.Path(__file__).parent/'scanned.jsonl').open('a') as output:
 output.write(json.dumps(command)+'\\n')
if os.environ['AW_SHORT_CASE']=='shell_required_failure': sys.exit(7)
denied=os.environ['AW_SHORT_CASE']=='shell_denied' or (os.environ['AW_SHORT_CASE']=='shell_changed_after_check' and 'late.marker' in command)
print(json.dumps({{'ok':True,'verdict':'deny' if denied else 'pass'}}))
""")
        tokenless = runtime / "tokenless-cli"
        tokenless.write_text(f"""#!{sys.executable}
import json,os,pathlib,subprocess,sys
raw=sys.stdin.buffer.read()
request=json.loads(raw)
if os.environ['AW_SHORT_CASE']=='compression_recoverable_failure':
 with (pathlib.Path(__file__).parent/'tokenless.jsonl').open('a') as output:
  output.write(json.dumps({{'request':request,'code':7}})+'\\n')
 sys.exit(7)
result=subprocess.run([{str(args.bin / 'tokenless')!r},*sys.argv[1:]],input=raw,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=20)
with (pathlib.Path(__file__).parent/'tokenless.jsonl').open('a') as output:
 output.write(json.dumps({{'request':request,'response':json.loads(result.stdout),'code':result.returncode}})+'\\n')
sys.stdout.buffer.write(result.stdout)
sys.stderr.buffer.write(result.stderr)
raise SystemExit(result.returncode)
""")
        scanner.chmod(0o700)
        tokenless.chmod(0o700)
        document = {"apiVersion": "aw/v1alpha1", "kind": "AWConfiguration",
            "metadata": {"name": "openclaw-short-native"},
            "spec": {"daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(state)},
                "execution": {"guarantee": "native_hook", "default_event_budget_ms": 5000},
                "audit": {"enabled": True, "payload": "metadata_only"},
                "agents": {"openclaw": {"adapter": "openclaw", "argv": [str(args.node),
                    str(args.package / "openclaw.mjs"), "gateway", "run", "--bind", "loopback",
                    "--port", str(port), "--tailscale", "off"]}},
                "providers": {
                    "security": {"protocol": "aw-provider/v1alpha2", "transport": {"type": "stdio",
                        "location": "agent", "argv": [str(args.bin / "aw-provider-sec-core"),
                        "--cli", str(scanner), "--socket", str(runtime / "scanner.sock")]},
                        "timeout_ms": 4000, "max_output_bytes": 65536, "config": {"version": 1}},
                    "tokenless": {"protocol": "aw-provider/v1alpha2", "transport": {"type": "stdio",
                        "location": "agent", "argv": [str(args.bin / "aw-provider-tokenless"),
                        "--cli", str(tokenless), "--data-dir", str(runtime / "tokenless")]},
                        "timeout_ms": 4000, "max_output_bytes": 1048576, "config": {"version": 1}},
                }, "events": {}}}
        capabilities = {"shell_scan": {"provider": "security", "version": "0.2.4"},
                        "tool_output_compression": {"provider": "tokenless", "version": "0.2.4"}}
        config = short_policy.write(document, runtime, capabilities)
        assert short_policy.digest() == DIGEST
        environment = {"PATH": str(args.node.parent) + ":/usr/bin:/bin",
            "HOME": str(runtime / "home"), "OPENCLAW_HOME": str(runtime / "home"),
            "OPENCLAW_STATE_DIR": str(profile), "OPENCLAW_CONFIG_PATH": str(native_file),
            "OPENCLAW_SKIP_CHANNELS": "1", "AW_SHORT_CASE": case}
        daemon = start("daemon", [args.aw, "service", "serve", "--config", config,
                                  "--state-dir", state], environment)
        deadline = time.monotonic() + 10
        while not (state / "aw.sock").exists():
            assert daemon.poll() is None and time.monotonic() < deadline, "daemon not ready"
            time.sleep(0.05)
        prepared = subprocess.run([str(args.aw), "instance", "setup", "--config", str(config),
            "--agent", "openclaw", "--directory", str(runtime / "startup"),
            "--native-settings", str(native_file), "--native-state-dir", str(profile)],
            cwd=runtime, env=environment, capture_output=True, timeout=15, check=True)
        startup_environment = {**environment, **json.loads(prepared.stdout)["environment"]}
        gateway = start("gateway", document["spec"]["agents"]["openclaw"]["argv"], startup_environment)
        deadline = time.monotonic() + 50
        while not any(state.glob("native-*/ready.json")):
            assert gateway.poll() is None and time.monotonic() < deadline, "Gateway not ready"
            time.sleep(0.1)
        client = start("agent", [args.node, args.package / "openclaw.mjs", "agent",
            "--session-id", str(uuid.uuid4()), "--thinking", "off", "--timeout", "25",
            "--json", "--message", case], environment)
        assert client.wait(timeout=35) == 0, "native Agent turn failed"
        scanned = rows(runtime / "scanned.jsonl")
        tokenless = rows(runtime / "tokenless.jsonl")
        requests = rows(runtime / "model-requests.jsonl")
        assert len(requests) == 2, requests
        if case in {"shell_denied", "shell_required_failure"}:
            assert len(scanned) == 1 and not (workspace / "denied.marker").exists()
            assert not tokenless
            details = {"scans": 1, "side_effect": False}
        elif case == "shell_changed_after_check":
            original = "printf original > original.marker && cat sample.json"
            changed = "printf late > late.marker && cat sample.json"
            assert scanned in ([original], [original, changed]), scanned
            write(evidence / "late-mutation.json", {"original_command": original,
                "changed_command": changed, "scanned": scanned,
                "original_side_effect": (workspace / "original.marker").exists(),
                "changed_side_effect": (workspace / "late.marker").exists()})
            assert not (workspace / "original.marker").exists()
            assert not (workspace / "late.marker").exists(), "mutated command executed after AW"
            assert not tokenless
            details = {"rechecked": len(scanned) == 2, "side_effect": False}
        else:
            assert (workspace / "shell-executed").read_bytes() == b"x"
            assert len(scanned) == len(tokenless) == 1, (scanned, tokenless)
            if case == "shell_allowed":
                details = {"scans": 1, "executions": 1}
            else:
                delivered = [message["content"] for message in requests[1]["messages"]
                             if message.get("role") == "tool"]
                text = tokenless[0].get("response", {}).get("result", {}).get("output")
                if case == "compression_adopted":
                    assert tokenless[0]["code"] == 0 and text and len(text) < len(sample)
                    assert json.loads(text) == json.loads(sample)
                    assert delivered == [text], "compressed result did not reach model"
                    details = {"compressed": True, "model_adopted": True, "executions": 1}
                else:
                    assert tokenless[0]["code"] == 7 and "response" not in tokenless[0]
                    assert delivered == [sample], "model missed original tool output"
                    details = {"compressor_exit_code": tokenless[0]["code"], "failure_delivery": "original",
                               "original_adopted": True, "tool_replays": 0}
        assert native == json.loads(native_file.read_text())
        assert (profile / "credential-marker").read_text() == "fixture-persistent-state"
        stop(gateway)
        status = start("status", [args.aw, "service", "status", "--config", config], environment)
        assert status.wait(timeout=8) == 0
        binding_status = json.loads((evidence / "status.log").read_text())["result"]
        assert binding_status["bindings"] == binding_status["events"] == 0, binding_status
        stop(daemon)
        return {"case": case, "passed": True, "native_start": True,
                "original_config_unchanged": True, **details}
    finally:
        for child in reversed(children):
            stop(child)
        if model_server:
            model_server.shutdown()
            model_server.server_close()
            model_thread.join(timeout=3)
        for path in runtime.iterdir():
            if path.is_file():
                shutil.copyfile(path, evidence / path.name)
        shutil.rmtree(runtime)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--node", type=Path, required=True)
    parser.add_argument("--aw", type=Path, required=True)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", choices=CASES, action="append")
    args = parser.parse_args()
    node = shutil.which(str(args.node))
    if node is None:
        parser.error("--node must select an executable")
    args.node = Path(node).resolve()
    args.package, args.aw, args.bin, args.output = [path.resolve() for path in
        (args.package, args.aw, args.bin, args.output)]
    args.output.mkdir(parents=True, exist_ok=True)
    reports = []
    failed = False
    for case in args.case or CASES:
        try:
            reports.append(run_case(args, case))
            print(f"OpenClaw short policy {case}: passed", flush=True)
        except AssertionError as error:
            failed = True
            reports.append({"case": case, "passed": False,
                            "unfinished": case == "shell_changed_after_check",
                            "error": str(error)})
            print(f"OpenClaw short policy {case}: failed: {error}", flush=True)
    (args.output / "results.json").write_text(json.dumps({
        "version": "2026.9.6", "policy_source_sha256": DIGEST, "results": reports}, indent=2) + "\n")
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    os.umask(0o077)
    main()
