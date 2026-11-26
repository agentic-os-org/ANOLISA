#!/usr/bin/env python3
"""Test the sight -> arbiter diagnosis path through the real Provider process.

A local mock observability source serves /api/interruptions (test fixture, NOT
real acceptance data). The Provider fetches interruptions from it and classifies
them deterministically. Verifies a delivered dead_loop yields a StuckLoop
diagnosis with Diagnose + Notify obligations and no model call, and that an
unreachable source leaves diagnosis Undetermined (never fabricated healthy).

Real acceptance against live AgentSight is run separately on a4 (eBPF host).
"""
import argparse
import hashlib
import http.server
import json
import subprocess
import tempfile
import threading
from pathlib import Path


def encode(v):
    return json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def invoke(binary, workspace, request):
    bound = dict(request)
    event = request["event"]
    agent, tool = event["agent"], event.get("tool", {})
    native_input = tool.get("input", event.get("input"))
    bound["identity"] = {
        "configuration": {"config_revision": request["config_revision"],
                          "deployment_id": None, "provenance": "unknown"},
        "instance": {"target": agent["binding_id"], "instance_id": agent["instance_id"],
                     "startup_generation": None, "managed_target": None,
                     "provenance": "application_reported"},
        "session": {"instance_id": agent["instance_id"], "native_session_id": event["session_id"],
                    "binding_generation": None, "provenance": "application_reported"},
        "invocation": {"task_id": None, "call_id": tool.get("call_id"),
                       "tool_name": tool.get("name"),
                       "input_sha256": hashlib.sha256(encode(native_input)).hexdigest(),
                       "provenance": "application_reported"},
    }
    bound["input_digest"] = "sha256:" + hashlib.sha256(encode(bound)).hexdigest()
    proc = subprocess.run([str(binary)], input=encode(bound), cwd=workspace,
                          env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                          capture_output=True, timeout=15, check=True)
    resp = json.loads(proc.stdout)
    diag = json.loads(proc.stderr)
    assert resp["status"] == "ok", resp
    return diag


class MockSight(http.server.BaseHTTPRequestHandler):
    events = []

    def do_GET(self):
        body = json.dumps(self.events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def start_mock(events):
    MockSight.events = events
    srv = http.server.HTTPServer(("127.0.0.1", 0), MockSight)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--binary", required=True, type=Path)
    args = ap.parse_args()
    binary = args.binary.resolve(strict=True)
    root = Path(tempfile.mkdtemp(prefix="diagnosis-smoke-"))
    workspace = root / "workspace"
    records = root / "records"
    workspace.mkdir(mode=0o700)
    records.mkdir(mode=0o700)

    srv, endpoint = start_mock([
        {"interruption_id": "a" * 32, "interruption_type": "dead_loop",
         "severity": "high", "resolved": False, "occurred_at_ns": 1},
        {"interruption_id": "b" * 32, "interruption_type": "dead_loop",
         "severity": "high", "resolved": False, "occurred_at_ns": 2},
    ])

    config = {
        "scenarios": ["diagnosis"],
        "task": {"allowed_resource_ids": [], "preserve_resource_ids": []},
        "adapter": "qoder", "workspace_path": str(workspace), "workspace_id": "diag-smoke",
        "tools": {"Bash": {"command_pointer": "/command"}}, "resources": {},
        "sight_endpoint": endpoint,
        "model": {"config_revision": "aw_request", "backend": {
            "kind": "bailian", "endpoint_url": "http://127.0.0.1:9",
            "model": "unused", "key_env": "DIAG_SMOKE_ABSENT_KEY"},
            "timeout_ms": 3000, "max_response_bytes": 4096, "transport": "loopback_test"},
        "record_dir": str(records), "max_sessions": 10,
        "max_session_bytes": 16 * 1024 * 1024, "max_storage_bytes": 32 * 1024 * 1024,
    }
    agent = {"adapter": "qoder", "binding_id": "b", "instance_id": "i"}
    base = {"api_version": "aw-provider/v1alpha2", "request_id": "diag",
            "method": "invoke", "config_revision": "a" * 64, "budget_ms": 5000,
            "allowed_effects": ["observe"], "config": config}

    def submit():
        r = dict(base); r["operation"] = "capture_task_scope"
        r["event"] = {"name": "input.submit", "agent": agent, "session_id": "s",
                      "turn_id": "t1", "input": {"text": "fix the build"},
                      "native": {"cwd": str(workspace)}}
        return invoke(binary, workspace, r)

    def tool_before(call_id):
        r = dict(base); r["operation"] = "evaluate_task_scope"
        r["event"] = {"name": "tool.before", "agent": agent, "session_id": "s",
                      "tool": {"name": "bash", "native_name": "Bash", "call_id": call_id,
                               "input": {"command": "cargo build"}, "result": None},
                      "native": {"cwd": str(workspace)}}
        return invoke(binary, workspace, r)

    assert submit()["code"] == "task_captured"
    diag = tool_before("call-1")
    assert diag["code"] == "shadow_evaluated", diag

    import glob
    log = glob.glob(str(records / "session-*" / "calls.jsonl"))[0]
    groups, order = {}, []
    for line in open(log):
        it = json.loads(line)
        cid = it["call"]
        if cid not in groups:
            groups[cid] = {}
            order.append(cid)
        groups[cid][it["stage"]] = it["data"]
    ev = groups[order[-1]]["result"]["evaluation"]
    d = [a for a in ev["answers"] if a["unit"] == "diagnosis"][0]
    print("diagnosis answer:", d["value"], d["reason"])
    assert d["value"] == "needs_attention", d
    assert d["reason"] == "stuck_loop", d
    obl = [o["action"]["kind"] for o in ev["outcome"]["obligations"]]
    assert "diagnose" in obl and "notify" in obl, obl
    assert not ev["model_called"], "diagnosis must not call the model"
    print("obligations:", obl)
    print("PASS: sight dead_loop delivered -> StuckLoop diagnosed, no model call")

    # Unreachable source: diagnosis must be Undetermined, not fabricated healthy.
    srv.shutdown()
    config2 = dict(config)
    config2["sight_endpoint"] = "http://127.0.0.1:1"  # nothing listening
    base2 = dict(base); base2["config"] = config2
    r = dict(base2); r["operation"] = "evaluate_task_scope"
    r["event"] = {"name": "tool.before", "agent": agent, "session_id": "s",
                  "tool": {"name": "bash", "native_name": "Bash", "call_id": "call-2",
                           "input": {"command": "cargo build"}, "result": None},
                  "native": {"cwd": str(workspace)}}
    assert invoke(binary, workspace, r)["code"] == "shadow_evaluated"
    groups2, order2 = {}, []
    for line in open(log):
        it = json.loads(line)
        cid = it["call"]
        if cid not in groups2:
            groups2[cid] = {}
            order2.append(cid)
        groups2[cid][it["stage"]] = it["data"]
    ev2 = groups2[order2[-1]]["result"]["evaluation"]
    d2 = [a for a in ev2["answers"] if a["unit"] == "diagnosis"][0]
    assert d2["value"] == "unknown" and d2["reason"] == "undetermined", d2
    print("PASS: unreachable source -> Undetermined (not fabricated healthy)")
    print("records:", records)


if __name__ == "__main__":
    main()
