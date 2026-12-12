"""Check wire receipts, decisions, native retries and cancellation with the locked Pi SDK."""

import argparse
from collections import Counter
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time

from sdk_attach import call, run_application


def provider(root: Path) -> None:
    request = json.load(sys.stdin)
    reply = {"api_version": request["api_version"], "request_id": request["request_id"], "status": "ok"}
    if request["method"] == "describe":
        reply["operations"] = [
            {"name": name, "events": ["model.before_request", "tool.before"], "effects": ["observe", "block"]}
            for name in ("check", "after")
        ]
    if request["method"] == "invoke":
        event = request["event"]
        assert event["agent"]["adapter"] == "pi" and event["native"] == {}
        assert "测试" not in json.dumps(event, ensure_ascii=False)
        row = dict(event["model_request"], session=event["session_id"])
        with (root / request["operation"]).open("a") as log:
            print(json.dumps(row), file=log)
        model = row["model"]
        if model == "cancelled":
            (root / "checking").touch()
            time.sleep(3)
        if request["operation"] == "check" and model == "fault":
            reply.update(status="error", error_code="example.failure")
        else:
            reply.update(input_digest=request["input_digest"], effects=[
                {"type": "block", "reason_code": "policy_denied"}
            ] if model == "denied" else [])
    print(json.dumps(reply))


def test(args: argparse.Namespace, root: Path, action: str) -> dict:
    (root / "node_modules").symlink_to(args.root.resolve() / "node_modules")
    app = root / "model.mjs"
    shutil.copy(Path(__file__).with_name(app.name), app)
    received = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            model = json.loads(body)["model"]
            received.append((model, sha256(body).hexdigest()))
            if model == "retry" and sum(m == "retry" for m, _ in received) == 1:
                self.send_response(503)
                self.send_header("retry-after-ms", "1")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"retry"}}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for delta, finish in [({"role": "assistant", "content": "ok"}, None), ({}, "stop")]:
                response = {"id": "chatcmpl-local", "object": "chat.completion.chunk",
                            "created": 1, "model": model, "choices": [
                                {"index": 0, "delta": delta, "finish_reason": finish}]}
                self.wfile.write(("data: " + json.dumps(response) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    env = {key: value for key, value in os.environ.items() if not key.startswith("AW_")}
    env.update(HOME=str(root), PI_MODEL_URL=f"http://127.0.0.1:{server.server_port}/v1", ACTION=action)
    aw = str(args.aw.resolve())
    config = root / "aw.json"
    steps = [
        {"id": "check", "provider": "policy", "operation": "check",
         "effects": ["observe", "block"], "on_error": action},
        {"id": "after", "provider": "policy", "operation": "after",
         "effects": ["observe"], "on_error": "report"},
    ]
    spec = {
        "daemon": {"startup": "on_demand", "endpoint": "auto", "state_dir": str(root / "state")},
        "execution": {"guarantee": "native_hook", "default_event_budget_ms": 8000},
        "audit": {"enabled": True, "payload": "metadata_only"},
        "agents": {"pi": {"adapter": "pi", "argv": [shutil.which("node"), str(app)]}},
        "providers": {"policy": {"protocol": "aw-provider/v1alpha2", "transport": {
            "type": "stdio", "location": "agent", "argv": [sys.executable, str(Path(__file__).resolve()),
                                                         "--provider", str(root)]},
            "config": {}, "timeout_ms": 5000, "max_output_bytes": 4096}},
        "events": {"model.before_request": {"enabled": True, "required": True, "steps": steps}},
    }
    if args.sdk_bridge:
        spec["execution"]["explicit_hooks"] = True
        if action == "report":
            spec["events"]["tool.before"] = {"enabled": True, "required": True, "steps": [
                dict(steps[0], id="tool", on_error="block", assurance="enforce")
            ]}
    config.write_text(json.dumps({"apiVersion": "aw/v1alpha1", "kind": "AWConfiguration",
                                  "metadata": {"name": "pi-model"}, "spec": spec}))
    config.chmod(0o600)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        if args.sdk_bridge and action == "block":
            # Before attachment, ordinary Pi workers can complete unguarded text prompts.
            legacy = root / "legacy.mjs"
            legacy.write_text("""
                export { createSession } from "./model.mjs";
                export async function runWorker({ withSession }) {
                  await withSession({ name: "offline" }, session => session.prompt("check"));
                }
            """)
            options = {"application": str(legacy), "configFile": str(config),
                       "executable": aw, "attachTimeoutMs": 100}
            source = f'import {{runPiWorker}} from "{args.sdk_bridge.resolve().as_uri()}";\n'
            source += f"await runPiWorker({json.dumps(options)});"
            result = call(["node", "--input-type=module", "-e", source], root, env, timeout=15)
            assert result[0] and "pi_model_profile_unavailable" in result[2] and not received, (result, received)
        code, out, err = run_application(aw, app, config, root, env, bridge=args.sdk_bridge, model_requests=True)
        (args.output / f"{action}.stderr").write_text(err)
        assert code == 0, (out, err)
        if args.sdk_bridge:
            policy = json.loads((root / "descriptor.json").read_text())["tool_policy"]
            assert policy == ({} if action == "block" else {"tool.before": {"enforce": ["*"]}}), policy
        status = json.loads(call([aw, "service", "status", "--config", config], root, env)[1])["result"]
        assert status["bindings"] == status["events"] == status["resources"]["usage"]["invocations"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        stopped = call([aw, "service", "stop", "--config", config], root, env, timeout=15)
        if not sys.exc_info()[0]:
            assert not thread.is_alive() and stopped[0] == 0, stopped
    checks, after = ([json.loads(s) for s in (root / name).read_text().splitlines()]
                     for name in ("check", "after"))
    assert Counter(c["model"] for c in checks) == Counter(same=2, retry=2, denied=1, fault=1, cancelled=1), checks
    same = [c for c in checks if c["model"] == "same"]
    assert len({c["session"] for c in same}) == len({c["request_id"] for c in same}) == 2
    assert same[0]["body_sha256"] == same[1]["body_sha256"]
    retry = [c for c in checks if c["model"] == "retry"]
    assert retry[0]["request_id"] == retry[1]["request_id"] and [c["attempt"] for c in retry] == [1, 2]
    expected = [c for c in checks if c["model"] in ("same", "retry") or
                (c["model"] == "fault" and action == "report")]
    assert sorted(after, key=str) == sorted(expected, key=str), after
    assert sorted(received) == sorted((c["model"], c["body_sha256"]) for c in expected), received
    return {"case": action, "passed": True, "checks": checks, "received": received}


if __name__ == "__main__":
    if sys.argv[1] == "--provider":
        provider(Path(sys.argv[2]))
    else:
        parser = argparse.ArgumentParser()
        parser.add_argument("--root", required=True, type=Path)
        parser.add_argument("--aw", required=True, type=Path)
        parser.add_argument("--output", required=True, type=Path)
        parser.add_argument("--sdk-bridge", type=Path)
        options = parser.parse_args()
        options.output.mkdir(parents=True, exist_ok=True)
        (options.output / "results.json").unlink(missing_ok=True)
        cases = []
        for mode in ("block", "report"):
            with tempfile.TemporaryDirectory(prefix="aw-pi-model-", dir="/tmp") as path:
                cases.append(test(options, Path(path), mode))
        (options.output / "results.json").write_text(json.dumps({"passed": True, "cases": cases}, indent=2))
