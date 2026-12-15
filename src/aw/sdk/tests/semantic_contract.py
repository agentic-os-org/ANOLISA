"""Run installed, framework-free consumers against the shared semantic protocol."""

from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import time

from direct_contract import exchange


def run(binary: str, command: list[str], root: Path, environment: dict[str, str]) -> None:
    for mode in ("block", "report", "empty"):
        case = root / f"semantic-{mode}"
        case.mkdir(mode=0o700)
        with tempfile.TemporaryDirectory(prefix="aws-", dir="/tmp") as state:
            run_case(
                binary,
                command,
                case,
                environment,
                mode,
                Path(state) / "s",
            )


def model_call(attempt: int, body: bytes) -> str:
    return "model.before_request/" + json.dumps({
        "request_id": "logical", "attempt": attempt, "api": "responses",
        "model": json.loads(body)["model"], "body_sha256": sha256(body).hexdigest(),
    }, sort_keys=True)


def run_case(
    binary: str,
    command: list[str],
    root: Path,
    environment: dict[str, str],
    mode: str,
    state: Path,
) -> None:
    empty = mode == "empty"
    state.mkdir(mode=0o700)
    provider = root / "policy.py"
    provider.write_text("""import json, sys
from pathlib import Path
r = json.load(sys.stdin)
out = {'api_version':r['api_version'],'request_id':r['request_id'],'status':'ok'}
if r['method'] == 'describe':
    out['operations'] = [{'name':'check','events':['input.submit','tool.before','turn.stop','model.before_request'],'effects':['observe','block']}, {'name':'record','events':['tool.after','session.start','compact.before','session.end'],'effects':['observe']}]
elif r['method'] == 'invoke':
    event = r['event']
    label = event['name']
    if label == 'compact.before':
        assert event['native'] == {} and 'turn_id' not in event
        assert r['allowed_effects'] == ['observe']
        if r['config'].get('metadata_only'):
            assert 'compaction_context' not in event
            label = 'metadata'
        else:
            assert event['compaction_context'] == dict(scope='history', messages=[dict(text='private-'+event['compaction']['id'])])
        label += '/' + event['compaction']['id'] + '/' + event['compaction']['trigger']
    if 'session_epoch' in event['native']:
        label += '/' + event['session_id'] + '/' + event['native']['session_epoch']
        if label.startswith('session.end/'): label += '/' + event['native']['reason']
    if label == 'model.before_request':
        assert event['native'] == {}
        label += '/' + json.dumps(event['model_request'], sort_keys=True)
    with Path(r['config']['calls']).open('a') as f: f.write(label+'\\n')
    deny = event.get('input', {}).get('text') == 'deny' or event.get('tool', {}).get('input', {}).get('command') == 'deny'
    deny = deny or (event['name'] == 'turn.stop' and event['native']['reason'] == 'timeout')
    model = event.get('model_request', {}).get('model')
    if model == 'fault':
        out.update(status='error', error_code='example.failure')
    else:
        deny = deny or model == 'denied'
        out['input_digest'] = r['input_digest']
        out['effects'] = [{'type':'block','reason_code':'policy_denied'}] if deny else []
print(json.dumps(out))
""")
    calls = root / "calls"
    observations = {"compact.before", "tool.after", "session.start", "session.end"}
    config = {
        "apiVersion": "aw/v1alpha1",
        "kind": "AWConfiguration",
        "metadata": {"name": "semantic-sdk"},
        "spec": {
            "daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(state)},
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": 3000},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "agents": {"app": {"adapter": "sdk", "argv": ["/bin/true"]}},
            "providers": {
                "policy": {
                    "protocol": "aw-provider/v1alpha2",
                    "transport": {
                        "type": "stdio",
                        "location": "agent",
                        "argv": [sys.executable, str(provider)],
                    },
                    "timeout_ms": 2000,
                    "max_output_bytes": 4096,
                    "config": {"calls": str(calls)},
                    "include_compaction_context": True,
                }
            },
            "events": {
                event: {
                    "enabled": True,
                    "required": True,
                    "steps": [
                        {
                            "id": "check",
                            "provider": "policy",
                            "operation": "record" if event in observations else "check",
                            "effects": (
                                ["observe"] if event in observations else ["observe", "block"]
                            ),
                            "on_error": "report" if event in observations else "block",
                        }
                    ],
                }
                for event in [
                    "session.start", "compact.before", "model.before_request", "input.submit",
                    "tool.before", "tool.after", "turn.stop", "session.end",
                ]
            },
        },
    }
    if empty:
        for event in config["spec"]["events"].values():
            event["steps"] = []
    else:
        spec = config["spec"]
        spec["events"]["model.before_request"]["steps"][0]["on_error"] = mode
        # A second observer shares the attempt but has no content grant.
        observer = dict(spec["providers"]["policy"])
        del observer["include_compaction_context"]
        observer["config"] = {"calls": str(calls), "metadata_only": True}
        spec["providers"]["metadata"] = observer
        steps = spec["events"]["compact.before"]["steps"]
        steps.append(dict(steps[0], id="metadata", provider="metadata"))
    path = root / "semantic.json"
    path.write_text(json.dumps(config))
    endpoint = state / "aw.sock"
    with (root / "semantic.log").open("wb") as log:
        service = subprocess.Popen(
            [binary, "service", "serve", "--config", str(path), "--state-dir", str(state)],
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 10
            while not endpoint.exists():
                if service.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError((root / "semantic.log").read_text())
                time.sleep(0.01)
            received = []

            class Model(BaseHTTPRequestHandler):
                def do_POST(self) -> None:
                    self.connection.settimeout(3)
                    received.append(self.rfile.read(int(self.headers["Content-Length"])))
                    self.send_response(204)
                    self.end_headers()

            with HTTPServer(("127.0.0.1", 0), Model) as server:
                worker = Thread(target=server.serve_forever, args=(0.05,))
                worker.start()
                try:
                    result = subprocess.run(
                        [*command, str(endpoint), f"http://127.0.0.1:{server.server_port}/v1/responses"],
                        cwd=root, env=dict(environment, AW_SEMANTIC_EMPTY=str(int(empty))),
                        text=True, capture_output=True, timeout=30,
                    )
                finally:
                    server.shutdown()
                    worker.join()
            assert result.returncode == 0, result.stdout + result.stderr
            allowed = '{"model": "allowed", "input": "测试"}'.encode()
            denied = '{"model": "denied", "input": "测试"}'.encode()
            fault = '{"model": "fault", "input": "测试"}'.encode()
            expected = [allowed, fault, allowed] if mode == "report" else [allowed, allowed]
            assert received == ([] if empty else expected), received
            status = exchange(endpoint, None, {"method": "status"})
            assert status["result"]["bindings"] == 0, status
            assert (calls.read_text().splitlines() if calls.exists() else []) == (
                []
                if empty
                else [
                    "session.start/restored/first-open",
                    "compact.before/first-open/manual",
                    "metadata/first-open/manual",
                    "session.end/restored/first-open/owner_closed",
                    "session.start/restored/resumed",
                    "compact.before/resumed/manual",
                    "metadata/resumed/manual",
                    "session.end/restored/resumed/owner_closed",
                    model_call(1, allowed),
                    model_call(2, fault),
                    model_call(3, denied),
                    model_call(4, allowed),
                    "session.start",
                    "input.submit",
                    "tool.before",
                    "tool.before",
                    "tool.after",
                    "turn.stop",
                    "session.end",
                ]
            )
            if not empty:
                reasons = {}
                failures = []
                for journal in state.rglob("*.jsonl"):
                    records = journal.read_text()
                    assert "测试" not in records
                    assert "private-first-open" not in records
                    entries = [json.loads(line)["record"] for line in records.splitlines()]
                    event = entries[0].get("plan", {}).get("event", {})
                    if event.get("name") == "model.before_request":
                        failures.extend(
                            entry["failure_action"] for entry in entries
                            if entry.get("kind") == "provider" and entry.get("status") == "error"
                        )
                    if event.get("session_id") == "session" and event.get("name") in {"turn.stop", "session.end"}:
                        reasons[event["name"]] = event["reason"]
                assert failures == [mode], failures
                assert reasons == {"turn.stop": "timeout", "session.end": "cancelled"}, reasons
        finally:
            service.terminate()
            try:
                service.wait(timeout=5)
            except subprocess.TimeoutExpired:
                service.kill()
                service.wait(timeout=5)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    for name in ("typescript", "python"):
        subprocess.run(
            [
                sys.executable,
                str(Path(__file__).with_name(name + "_package.py")),
                str(Path(args.bin) / "aw"),
            ],
            check=True,
            timeout=240,
        )
    (output / "result.json").write_text(
        json.dumps({"status": "passed", "packages": 2, "protocol": "aw-hook-source/v1",
                    "lifecycle": ["session.start", "compact.before", "turn.stop", "session.end"]})
    )


if __name__ == "__main__":
    main()
