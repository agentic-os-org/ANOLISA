"""Exercise the published ACP client and a real local AW observation Provider."""

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time


def record(path: Path) -> None:
    request = json.load(sys.stdin)
    reply = {"api_version": request["api_version"], "request_id": request["request_id"], "status": "ok"}
    if request["method"] == "describe":
        reply["operations"] = [{"name": "record", "events": ["session.end"], "effects": ["observe"]}]
    elif request["method"] == "invoke":
        with path.open("a") as calls:
            print(json.dumps(request["event"]), file=calls)
        reply.update(input_digest=request["input_digest"], effects=[])
    print(json.dumps(reply))


def run(binary: Path, npm: Path, output: Path) -> None:
    output.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="aw-acp-") as tmp:
        root = Path(tmp)
        model = root / "offline.mjs"
        llm = npm / "node_modules/@deepseek-ai/dsh-llm/lib/index.js"
        model.write_text(f'import {{ LlmAdapter }} from {json.dumps(llm.as_uri())};\n'
                         'export const inject = ["llm"];\n'
                         'export function apply(ctx) {ctx.llm.registerAdapter(["deepseek-official"], new LlmAdapter());}\n')
        (root / "patch.json").write_text(json.dumps([
            {"id": "llm-deepseek", "disabled": True}, {"id": "session-title-llm", "disabled": True},
            {"insert": [{"id": "offline-model", "name": model.as_uri()}]},
        ]))
        state, calls, config = root / "state", output / "events.jsonl", root / "aw.json"
        state.mkdir(mode=0o700)
        config.write_text(json.dumps({"apiVersion": "aw/v1alpha1", "kind": "AWConfiguration",
            "metadata": {"name": "acp-owner"}, "spec": {
                "daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(state)},
                "execution": {"guarantee": "native_hook", "default_event_budget_ms": 3000},
                "audit": {"enabled": True, "payload": "metadata_only"},
                "agents": {"app": {"adapter": "sdk", "argv": ["/bin/true"]}},
                "providers": {"trace": {"protocol": "aw-provider/v1alpha1", "transport": {
                    "type": "stdio", "location": "agent", "argv": [sys.executable, str(Path(__file__).resolve()), "--record", str(calls)]},
                    "timeout_ms": 1000, "max_output_bytes": 4096, "config": {}}},
                "events": {"session.end": {"enabled": True, "required": True, "steps": [{"id": "end",
                    "provider": "trace", "operation": "record", "effects": ["observe"], "on_error": "report"}]}}
            }}))
        endpoint = state / "aw.sock"
        with (output / "service.log").open("w") as log:
            service = subprocess.Popen([binary, "service", "serve", "--config", config, "--state-dir", state], stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 10
                while not endpoint.exists():
                    if service.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError((output / "service.log").read_text())
                    time.sleep(0.01)
                with (output / "native.log").open("w") as stderr:
                    child = subprocess.Popen(["node", str(Path(__file__).with_name("acp-owner.mjs")), str(npm), str(root), str(endpoint)],
                                             start_new_session=True, stdout=subprocess.PIPE, stderr=stderr, text=True)
                    try:
                        stdout, _ = child.communicate(timeout=35)
                    finally:
                        if child.poll() is None:
                            os.killpg(child.pid, signal.SIGKILL)
                            child.wait()
                assert child.returncode == 0, (output / "native.log").read_text()
                session = json.loads(stdout)["session_id"]
                events = [json.loads(line) for line in calls.read_text().splitlines()]
                assert len(events) == 2 and {e["session_id"] for e in events} == {session}, events
                assert {e["native"]["reason"] for e in events} == {"acp_session_closed"}, events
                assert {e["agent"]["binding_id"] for e in events} == {"app"}, events
                instances = {e["agent"]["instance_id"] for e in events}
                assert len(instances) == 1 and all(instances), events
                epochs = [e["native"]["session_epoch"] for e in events]
                assert all(epochs) and len(set(epochs)) == 2, events
                status = subprocess.check_output([binary, "service", "status", "--config", config], text=True, timeout=5)
                counters = json.loads(status)["result"]
                assert counters["bindings"] == 0 and counters["events"] == 0, counters
            finally:
                service.terminate()
                try:
                    service.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    service.kill()
                    service.wait()
        (output / "result.json").write_text(json.dumps([{"case": "acp-owner-close", "passed": True}]) + "\n")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--record"]:
        record(Path(sys.argv[2]))
    else:
        parser = argparse.ArgumentParser()
        parser.add_argument("--bin", type=Path, required=True)
        parser.add_argument("--npm", type=Path, required=True)
        parser.add_argument("--output", type=Path, required=True)
        args = parser.parse_args()
        run(args.bin.resolve() / "aw", args.npm.resolve(), args.output.resolve())
