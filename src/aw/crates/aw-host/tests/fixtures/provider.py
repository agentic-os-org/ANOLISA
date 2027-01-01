"""One bounded process per method; faults are selected by fixture-owned inputs."""

import json
import os
from pathlib import Path
import signal
import sys
import time


directory = Path(sys.argv[1])
preparation_mode = sys.argv[2]
pid = os.getpid()
started = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
pid_temporary = directory / f"{pid}.pid.tmp"
pid_temporary.write_text(f"{pid} {started}")
pid_temporary.replace(directory / f"{pid}.pid")

raw = sys.stdin.buffer.read()
request = json.loads(raw)
method = request["method"]
record = {
    "request": request,
    "cwd": os.getcwd(),
    "environment": dict(os.environ),
    "arguments": sys.argv[3:],
    "input_bytes": len(raw),
}
temporary = directory / f"{request['request_id']}.json.tmp"
temporary.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
temporary.replace(directory / f"{request['request_id']}.json")

reply = {
    "api_version": "aw-provider/v1alpha2",
    "request_id": request["request_id"],
    "status": "ok",
}
scenario = "normal"
if preparation_mode.startswith(f"{method}-"):
    scenario = preparation_mode[len(method) + 1 :]
if preparation_mode == "slow-preparation":
    time.sleep(0.5 if method == "describe" else 3.0)

if method == "describe" and preparation_mode == "arbiter":
    reply["operations"] = [
        {"name": "evaluate", "events": ["tool.before"], "effects": ["observe", "block", "ask"],
         "decision": True, "binding": True}
    ]
elif method == "describe" and preparation_mode == "executor":
    reply["operations"] = [
        {"name": "checkpoint", "events": ["tool.before"], "effects": ["observe"],
         "obligation_kinds": ["snapshot", "audit"]}
    ]
elif method == "execute_obligation":
    assert preparation_mode == "executor"
    assert "event" not in request
    scenario = request["obligation"].get("parameters", {}).get("scenario", "completed")
    if scenario == "crash-window":
        (directory / "confirmed-snapshot").touch()
        time.sleep(4)
    if scenario == "timeout":
        time.sleep(4)
    reply["input_digest"] = request["input_digest"]
    reply["obligation_status"] = "skipped" if scenario == "skipped" else "completed"
    if scenario in ("completed", "wrong-digest"):
        (directory / f"confirmed-{request['obligation']['kind']}").touch()
elif method == "describe":
    names = os.environ.get("AW_HOST_OPERATIONS", "check,second,record").split(",")
    reply["operations"] = [
        {
            "name": name,
            "events": ["tool.before", "tool.after"],
            "effects": ["observe", "block"],
        }
        for name in names
        if name
    ]
    reply["operations"].append({"name":"submit", "events":["input.submit"], "effects":["observe", "block"]})
    reply["operations"].append({
        "name": "lifecycle",
        "events": ["session.start", "session.end"],
        "effects": ["observe"],
    })
    reply["operations"].append({
        "name": "stop",
        "events": ["turn.stop"],
        "effects": ["observe", "block"],
    })
    reply["operations"].append({
        "name": "stop_second",
        "events": ["turn.stop"],
        "effects": ["observe", "block"],
    })
    reply["operations"].append({
        "name": "replace", "events": ["tool.after"], "effects": ["replace_result"]
    })
    if preparation_mode == "binding":
        reply["operations"].append({
            "name": "model", "events": ["model.before_request"], "effects": ["observe"]
        })
        for operation in reply["operations"]:
            operation["binding"] = True
elif method == "invoke":
    native = request["event"]["native"]
    scenario = native.get("scenario", request["config"].get("scenario"))
    if request["config"].get("ignore_sigterm"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        (directory / "ignoring-sigterm").touch()
    delay = request["config"].get("delays_ms", {}).get(request["operation"], 0)
    time.sleep(min(delay, 5000) / 1000)
    if scenario == "wait":
        release = directory / f"release-{native.get('release', 'unused')}"
        deadline = time.monotonic() + 5.0
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.005)
        if not release.exists():
            sys.exit(90)
    reply["input_digest"] = request["input_digest"]
    reply["effects"] = []
    if scenario in ["block", "observe", "wait"]:
        effect = "observe" if scenario == "wait" else scenario
        reply["effects"] = [{"type": effect, "reason_code": "fixture_policy"}]
    if scenario == "replace" and request["operation"] == "replace":
        text = request["config"].get("replacement", "short result")
        reply["effects"] = [{"type": "replace_result", "text": text}]
    if preparation_mode == "arbiter":
        assert request["decision"] is True
        if scenario == "arbiter-timeout":
            time.sleep(4)
        reply["decision"] = scenario if scenario in ("allow", "block", "ask", "abstain") else "allow"
        reply["effects"] = []
        if scenario == "ask":
            reply.update(reason_code="approval_required", reason="Review tool", requested_permissions={"paths":["/tmp"]})
        if scenario == "direct-block":
            reply["effects"] = [{"type": "block"}]
        if scenario == "route-unknown":
            reply["obligations"] = [{"kind": "snapshot"}, {"kind": "private-unmapped-kind"}]
        if scenario.startswith("snapshot-"):
            reply["obligations"] = [
                {"kind": "snapshot", "parameters": {"scenario": scenario.removeprefix("snapshot-").removesuffix("-reversed")}},
            ]
            if scenario in ("snapshot-completed", "snapshot-completed-reversed", "snapshot-skipped-reversed"):
                reply["obligations"].append({"kind": "audit"})
            if scenario.endswith("-reversed"):
                reply["obligations"].reverse()

if scenario == "wrong-id":
    reply["request_id"] = "uncorrelated-response"
elif scenario == "wrong-digest":
    reply["input_digest"] = "sha256:" + "0" * 64
elif scenario == "extra-effects":
    reply["effects"] = [{"type": "ask"}]
elif scenario == "provider-error":
    reply = {
        "api_version": "aw-provider/v1alpha2",
        "request_id": request["request_id"],
        "status": "error",
        "error_code": "fixture.private_failure",
    }
elif scenario == "invalid-json":
    sys.stdout.buffer.write(b"{invalid-json private-stdout")
    sys.exit(0)
elif scenario in ["stdout-limit", "stderr-limit"]:
    descriptor = 1 if scenario == "stdout-limit" else 2
    os.write(descriptor, b"x" * 8192)

sys.stderr.buffer.write(b"fixture diagnostic\xff")
sys.stdout.write(json.dumps(reply, ensure_ascii=False))
if scenario == "extra-document":
    sys.stdout.write("\n{}")
sys.exit(17 if scenario == "nonzero" else 0)
