"""Exercise public SDK registration and callbacks from a real application process."""

import json
import os
from pathlib import Path
import sys
import tempfile

from contract_harness import FIXTURE, exchange, owner, serve


def run(binary: str) -> None:
    with tempfile.TemporaryDirectory(prefix="aw-sdk-contract-") as temporary:
        root = Path(temporary)
        config = {"apiVersion": "aw/v1alpha1", "kind": "AWConfiguration",
                  "metadata": {"name": "sdk-contract"}, "spec": {
                      "daemon": {"startup": "on_demand", "endpoint": "auto", "state_dir": "auto"},
                      "execution": {"guarantee": "native_hook", "default_event_budget_ms": 1000},
                      "audit": {"enabled": True, "payload": "metadata_only"},
                      "agents": {"app": {"adapter": "qoder-sdk", "argv": ["/bin/true"]}},
                      "providers": {}, "events": {
                          name: {"enabled": True, "required": False, "steps": []}
                          for name in ("tool.before", "tool.after")}}}
        path = root / "config.json"
        state = root / "state"
        state.mkdir(mode=0o700)
        management, endpoint = state / "aw.sock", state / "io.sock"
        with serve(binary, path, config, endpoint, root / "service.log", stop_timeout=10) as service:
            status = exchange(endpoint, None, {"method": "status"})
            identity = status["identity"]
            assert status["result"]["sdk_protocol"] == FIXTURE["sdk_protocol"]

            def call(operation: dict) -> dict:
                response = exchange(endpoint, identity, operation)
                assert response["error"] is None, response
                return response["result"]

            def register(command: dict) -> dict:
                return call({"method": "registration", "command": command})

            key = {"request_id": "sdk-contract", "owner": owner()}
            prepared = register({"action": "register_sdk", "sdk_version": FIXTURE["sdk_protocol"],
                                 "availability": "native_fallback", "key": key, "target": "app",
                                 "capabilities": {"adapter": "qoder-sdk", "version": "public-hooks/v1",
                                                  "entrypoint": "sdk-worker", "events": {
                                                      "tool.before": ["observe"], "tool.after": ["observe"]}},
                                 "cwd": str(root), "environment": {}})
            assert prepared["state"] == "pending_ready"
            assert register({"action": "query", "key": key})["handle"] == prepared["handle"]
            register({"action": "ready", "handle": prepared["handle"], "policy_revision": prepared["policy_revision"]})
            scope = call({"method": "open_scope", "parent_id": prepared["handle"]["binding"]["instance_id"],
                          "pid": os.getpid(), "cwd": str(root), "environment": {}})
            sid = scope["instance_id"]
            policy = call({"method": "scope_policy", "instance_id": sid})
            call({"method": "acknowledge_scope", "instance_id": sid})
            for event, name in [("tool.before", "PreToolUse"), ("tool.after", "PostToolUse")]:
                native = dict(FIXTURE["native_before"], cwd=str(root), hook_event_name=name)
                if event == "tool.after":
                    native["tool_response"] = "sdk"
                step = next(iter(policy["events"][event]["steps"]))
                response = call({"method": "sdk_callback", "instance_id": sid, "event": event,
                                 "step_id": step, "native_input": native, "close": False})
                assert response == FIXTURE["neutral_callback"]
            call({"method": "release_instance", "instance_id": sid})
            assert register({"action": "release", "handle": prepared["handle"]})["state"] == "released"
            assert exchange(management, identity, {"method": "status"})["result"]["bindings"] == 0
            assert exchange(management, identity, {"method": "stop"})["result"]["stopping"]
            service.wait(timeout=10)
            assert service.returncode == 0
            facts = []
            for journal in (state / "journal").glob("*.jsonl"):
                for line in journal.read_text().splitlines():
                    plan = json.loads(line)["record"].get("plan", {})
                    if "executionEvent" in plan:
                        facts.append(plan["executionEvent"])
            for event in ("tool.before", "tool.after"):
                assert any(fact["data"]["name"] == event for fact in facts), facts
            print(json.dumps({"status": "passed", "protocol": FIXTURE["sdk_protocol"],
                              "cases": ["direct_peer", "register", "query", "ready", "scope", "before", "after", "release", "public_native_facts"]}))


if __name__ == "__main__":
    run(str(Path(sys.argv[1]).resolve()))
