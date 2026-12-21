"""Verify single-use approvals with the real Service, published Pi SDK and a local Responses model."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading

from sdk_attach import call


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        last = body["input"][-1]
        tool = last.get("role") == "user"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        def emit(kind, **fields):
            data = json.dumps(dict(type=kind, **fields))
            self.wfile.write(f"event: {kind}\ndata: {data}\n\n".encode())
        emit("response.created", response={"id": "resp_fixture", "status": "in_progress"})
        if tool:
            prompt = json.dumps(last)
            number = "9007199254740993" if "rounded" in prompt else "3.0"
            if "duplicate-literal" in prompt:
                number += ', "timeout": 3'
            if "duplicate-escaped" in prompt:
                number += r', "\u0074imeout": 3'
            raw = '{ "command" : "printf original >> marker", "timeout" : ' + number + ' }'
            item = dict(type="function_call", id="fc_fixture", call_id="reused", name="bash", arguments="")
            emit("response.output_item.added", output_index=0, item=item)
            if "missing-raw" not in prompt:
                for chunk in (raw[:12], raw[12:]):
                    emit("response.function_call_arguments.delta", output_index=0, delta=chunk)
            item["arguments"] = raw.replace("3.0", "3.0000000000000001") if "final-mismatch" in prompt else raw
        else:
            item = dict(type="message", id="msg_fixture", role="assistant", status="completed",
                        content=[dict(type="output_text", text="OK", annotations=[])])
            emit("response.output_item.added", output_index=0, item=item)
        emit("response.output_item.done", output_index=0, item=item)
        emit("response.completed", response={"id": "resp_fixture", "status": "completed", "output": [item],
                                             "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ["aw", "root", "output"]:
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--sdk-bridge", type=Path, help="installed Pi SDK adapter entrypoint")
    args = parser.parse_args()
    aw, npm, output = [p.resolve() for p in (args.aw, args.root, args.output)]
    fixture = Path(__file__).resolve().parent
    sdk = fixture.parents[4] / "sdk/typescript/src"
    bridge = args.sdk_bridge.resolve() if args.sdk_bridge else sdk / "pi.mjs"
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="aw-pi-approval-") as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        root = Path(tmp)
        (root / "node_modules").symlink_to(npm / "node_modules")
        app = root / "approval-app.mjs"
        shutil.copy(fixture / app.name, app)
        wrapper = root / "launcher"
        wrapper.write_text("#!/bin/sh\nprintf wrapped >> marker\nexec /bin/bash -c \"$1\"\n")
        wrapper.chmod(0o700)
        node = shutil.which("node")
        env = {**os.environ, "HOME": tmp, "PI_MODEL_URL": f"http://127.0.0.1:{server.server_port}/v1",
               "AW_TEST_BINARY": str(aw), "PI_TEST_TRANSPORT": (sdk / "transport.mjs").as_uri()}
        config = root / "aw.json"
        config.write_text(json.dumps({
            "apiVersion": "aw/v1alpha1", "kind": "AWConfiguration", "metadata": {"name": "pi-approvals"},
            "spec": {"daemon": {"startup": "on_demand", "endpoint": "auto", "state_dir": str(root / "state")},
                     "audit": {"enabled": True, "payload": "metadata_only"},
                     "execution": {"guarantee": "native_hook", "default_event_budget_ms": 5000},
                     "agents": {"pi": {"adapter": "pi", "argv": [node, str(app)]}},
                     "providers": {"p": {"protocol": "aw-provider/v1alpha2",
                        "transport": {"type": "stdio", "location": "agent",
                                      "argv": [sys.executable, str(fixture / "policy.py"), tmp, "approval"]},
                        "timeout_ms": 2000, "max_output_bytes": 65536, "config": {}}},
                     "events": {"tool.after": {"enabled": True, "steps": [
                        {"id": "record", "provider": "p", "operation": "record", "effects": ["observe"], "on_error": "report"}]},
                        "tool.before": {"enabled": True, "required": True, "match": {"tools": ["bash"]},
                        "approval_timeout_ms": 2500, "steps": [
                            {"id": "confirm", "provider": "p", "operation": "confirm", "effects": ["ask"], "on_error": "block"},
                            {"id": "wrap", "provider": "p", "operation": "wrap", "effects": ["replace_input"], "on_error": "block"}]}}}
        }))
        config.chmod(0o600)
        descriptor = root / "descriptor.json"
        def compile_profile(name):
            return call([aw, "config", "descriptor", "--config", config, "--agent", "pi", "--profile", name], root, env)
        code, _, err = compile_profile("pi-worker-hooks")
        assert code and "requested effect is not supported" in err, err
        launcher = root / "launcher.mjs"
        def worker(options, environment):
            launcher.write_text(f'import {{runPiWorker}} from {json.dumps(bridge.as_uri())};\n'
                                'import {present} from "./approval-app.mjs";\n'
                                f'await runPiWorker({{application:{json.dumps(str(app))},configFile:{json.dumps(str(config))},'
                                f'executable:{json.dumps(str(aw))},{options}}});\n')
            return call([node, launcher], root, environment, timeout=90)

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            code, out, err = worker("", env)
            (output / "unattended.log").write_text(out + err)
            assert code and "binding_preflight" in err and not (root / "allow").exists(), err
            results = [{"scenario": "unattended", "status": "passed", "executions": 0}]
            for mode in ["handoff", "plain", "observe"]:
                if mode != "handoff":
                    code, _, err = call([aw, "service", "stop", "--config", config], root, env)
                    assert code == 0, err
                    policy = json.loads(config.read_text())
                    steps = policy["spec"]["events"]["tool.before"]["steps"]
                    if mode == "plain":
                        del policy["spec"]["events"]["tool.after"]
                        wrapper_step = steps.pop()
                    else:
                        steps.insert(0, {"id": "observer", "provider": "p", "operation": "observe",
                                         "effects": ["observe"], "on_error": "report"})
                    config.write_text(json.dumps(policy))
                code, out, err = compile_profile("pi-worker-approvals")
                assert code == 0, err
                descriptor.write_text(out)
                descriptor.chmod(0o600)
                code, out, err = worker(f'descriptorFile:{json.dumps(str(descriptor))},onApprovalRequested:present',
                                        {**env, "PI_APPROVAL_MODE": mode})
                (output / (mode + ".log")).write_text(out + err)
                assert code == 0, err
                status = json.loads(call([aw, "service", "status", "--config", config], root, env)[1])["result"]
                assert status["bindings"] == status["events"] == status["resources"]["usage"]["invocations"] == 0, status
                records = [json.loads(line) for line in (root / "policy-events.jsonl").read_text().splitlines()]
                after = [r for r in records if r["name"] == "tool.after"]
                assert len(after) == 1, after
                if mode == "observe":
                    rows = [json.loads(line)["record"] for path in (root / "state").rglob("*.jsonl")
                            for line in path.read_text().splitlines()]
                    outcomes = [row for row in rows if row.get("phase") == "completed"
                                and row.get("call", {}).get("step_id") == "observer"]
                    assert any(row["status"] == "ok" for row in outcomes), outcomes
                    faults = [row for row in outcomes if row["status"] == "error"]
                    assert [(r["failure"], r["failure_action"]) for r in faults] == [("provider", "report")], faults
                results.extend(json.loads((root / "results.json").read_text()))
            code, _, err = call([aw, "service", "stop", "--config", config], root, env)
            assert code == 0, err
            before = policy["spec"]["events"]["tool.before"]
            before["steps"].pop(0)
            before["steps"].insert(0, wrapper_step)
            config.write_text(json.dumps(policy))
            code, _, err = compile_profile("pi-worker-approvals")
            assert code and "Pi input replacement must follow approval" in err, err
            code, _, err = worker("onApprovalRequested:present", env)
            assert code and "registration_adapter_unsupported" in err, err
            results.append({"scenario": "rewrite-before-approval", "status": "passed", "executions": 0})
            code, _, err = call([aw, "service", "stop", "--config", config], root, env)
            assert code == 0, err
            before["steps"].pop(0)
            before["match"]["tools"] = ["bash", "native:pi:read"]
            config.write_text(json.dumps(policy))
            code, _, err = compile_profile("pi-worker-approvals")
            assert code and "approval must select only bash" in err, err
            code, _, err = worker("onApprovalRequested:present", env)
            assert code and "registration_adapter_unsupported" in err, err
            results.append({"scenario": "unsupported-selector", "status": "passed", "executions": 0})
            code, _, err = call([aw, "service", "stop", "--config", config], root, env)
            assert code == 0, err
            policy["spec"]["events"] = {"permission.request": {
                "enabled": True, "required": True, "match": {"tools": ["bash"]},
                "approval_timeout_ms": 2500, "steps": []}}
            config.write_text(json.dumps(policy))
            code, _, err = compile_profile("pi-worker-approvals")
            assert code and "Adapter evidence lacks an enabled event" in err, err
            code, out, err = worker("onApprovalRequested:present", env)
            (output / "permission-only.log").write_text(out + err)
            assert code and "binding_preflight" in err, err
            results.append({"scenario": "permission-only-unsupported", "status": "passed", "executions": 0})
            (output / "results.json").write_text(json.dumps(results, indent=2))
            print(json.dumps({"passed": True, "cases": len(results)}))
        finally:
            call([aw, "service", "stop", "--config", config], root, env, timeout=15)
            server.shutdown()
            thread.join(timeout=5)


if __name__ == "__main__":
    main()
