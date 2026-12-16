"""Verify single-use approvals with installed wheels, a loopback model, and real AW."""

import json
import sys

# Scope preparation starts a fresh interpreter for each Provider request.
if __name__ == "__main__" and sys.argv[1:] == ["--provider"]:
    request = json.load(sys.stdin)
    reply = {k: request[k] for k in ("api_version", "request_id")}
    reply["status"] = "ok"
    if request["method"] == "describe":
        reply["operations"] = [
            {"name": "confirm", "events": ["tool.before"], "effects": ["ask"]}
        ]
    elif request["method"] == "invoke":
        reply["input_digest"] = request["input_digest"]
        reply["effects"] = [
            {"type": "ask", "reason_code": "confirm_tool", "text": "Review this call"}
        ]
    print(json.dumps(reply))
    raise SystemExit(0)

import argparse
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
import time

AW_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(AW_ROOT / "tests"))
from sdk_resident import attach_claude_worker, prepare_claude_wheel


class Messages(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        results = [b for m in request.get("messages", []) if isinstance(m.get("content"), list)
                   for b in m["content"] if b.get("type") == "tool_result"]
        if self.path.endswith("count_tokens"):
            body = b'{"input_tokens":1}'
            media = "application/json"
        else:
            block = {"type": "tool_use", "id": "shared-model-id", "name": "Bash", "input": {}}
            delta = {"type": "input_json_delta", "partial_json": self.server.raw}
            reason = "tool_use"
            if results:
                self.server.result = results[-1]
                block = {"type": "text", "text": ""}
                delta = {"type": "text_delta", "text": "done"}
                reason = "end_turn"
            events = [
                {"type": "message_start", "message": {
                    "type": "message", "id": "msg_fixture", "role": "assistant",
                    "model": "claude-sonnet-4-6", "content": [], "stop_reason": None,
                    "usage": {"input_tokens": 1, "output_tokens": 1}}},
                {"type": "content_block_start", "index": 0, "content_block": block},
                {"type": "content_block_delta", "index": 0, "delta": delta},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 1}},
                {"type": "message_stop"},
            ]
            body = "".join(f'event: {e["type"]}\ndata: {json.dumps(e)}\n\n' for e in events).encode()
            media = "text/event-stream"
        self.send_response(200)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def endpoint(raw):
    with ThreadingHTTPServer(("127.0.0.1", 0), Messages) as server:
        server.raw = raw
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=2)
            assert not thread.is_alive()


RAW = '{ "command" : "printf x >> marker", "timeout": 1e4 }'


async def worker(root, event):
    from aw_sdk import AwError
    from aw_sdk.claude import ResidentClaude
    from aw_sdk.transport import rpc
    from claude_agent_sdk import ClaudeAgentOptions, PermissionResultDeny

    seen = {}
    observations = []
    paired = asyncio.Event()
    duplicate_rejected = asyncio.Event()

    async def presenter(request, cancel):
        call = request["toolCall"]
        directory = Path(call["cwd"])
        case = directory.name
        assert case not in seen and call["rawInputJson"] == RAW and request["event"] == event
        assert (call["name"], call["nativeName"]) == ("bash", "Bash")
        assert directory == root / case
        seen[case] = request
        if case in {"allow_once", "reject_once"}:
            if {"allow_once", "reject_once"} <= seen.keys():
                paired.set()
            await paired.wait()
        if case == "duplicate":
            connection = resident.instance.connection
            op = {"method": "approval_reply", "instance_id": connection["handle"]["binding"]["instance_id"],
                  "response": {"version": "aw-approval/v1alpha1", "requestId": request["requestId"],
                               "decision": "reject_once"}}
            async def reply():
                return await rpc(resident.instance.endpoint, connection["identity"], op, 2000)
            assert (await reply())["result"]["accepted"]
            try:
                await reply()
            except AwError as error:
                assert str(error) in {"approval_unknown", "approval_closed"}, error
                duplicate_rejected.set()
            else:
                raise AssertionError("duplicate approval reply accepted")
            return "reject_once"
        if case == "stale-cwd":
            directory.rename(root / "previous-cwd")
            directory.mkdir()
            return "allow_once"
        if case == "veto":
            return "allow_once"
        if case == "expiry":
            await cancel.wait()
            return "allow_once"
        return case

    resident = ResidentClaude.from_config(str(root / "aw.json"), descriptor_file=str(root / "descriptor"),
                                           on_approval_requested=presenter)
    resident.instance.timeout_ms = 5000
    resident.listen()
    (root / "application-started").touch()

    async def call(case):
        cwd = root / case
        cwd.mkdir()
        raw = RAW
        if case.startswith("lossy"):
            token = "9007199254740993" if case == "lossy-int" else "1.0000000000000001"
            raw = RAW.replace("1e4", token)
        elif case == "background":
            raw = RAW[:-1] + ',"run_in_background":true}'
        async def native_deny(name, arguments, context):
            assert name == "Bash" and context.tool_use_id and arguments == json.loads(raw)
            return PermissionResultDeny(message="native application veto")

        with endpoint(raw) as server:
            options = ClaudeAgentOptions(
                cwd=cwd, env={"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                              "ANTHROPIC_API_KEY": "fixture", "CLAUDE_CONFIG_DIR": str(cwd / "config")},
                model="claude-sonnet-4-6", tools=["Bash"], setting_sources=[], max_turns=2,
                can_use_tool=native_deny if case == "application-veto" else None,
                allowed_tools=["Bash"] if event == "tool.before" else [],
                settings=json.dumps({"permissions": {"deny": ["Bash(printf *)"]}}) if case == "veto" else None,
            )
            client = resident.create_client(options)
            try:
                await client.connect()
                pid = client._transport.delegate._process.pid
                assert b"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1" in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
                await client.query("Run the Bash fixture once.")
                async for _ in client.receive_response():
                    pass
            finally:
                await client.disconnect()
            assert not Path(f"/proc/{pid}").exists()
            result = server.result
            marker = cwd / "marker"
            actual = marker.read_text() if marker.exists() else ""
            assert actual == ("x" if case == "allow_once" else ""), (case, actual, result)
            if case == "stale-cwd":
                assert not (root / "previous-cwd/marker").exists()
            assert bool(result.get("is_error")) == (case != "allow_once"), (case, result)
            if case in seen:
                assert result["tool_use_id"] == seen[case]["toolCall"]["toolCallId"]
            if case == "application-veto":
                assert "native application veto" in str(result["content"])
            observations.append({"case": f"{event}-{case}", "executions": len(actual),
                                 "prompts": int(case in seen), "passed": True})
            print(event, case, "executions", len(actual), "prompts", int(case in seen), flush=True)

    try:
        await asyncio.gather(call("allow_once"), call("reject_once"))
        for case in ("cancelled", "expiry", "background", "lossy-int", "lossy-decimal", "duplicate", "stale-cwd", "veto"):
            await call(case)
        if event == "permission.request":
            await call("application-veto")
        expected = {"allow_once", "reject_once", "cancelled", "expiry", "duplicate", "stale-cwd"}
        assert set(seen) == (expected | {"veto"} if event == "tool.before" else expected)
        assert duplicate_rejected.is_set()
        assert len({r["instanceId"] for r in seen.values()}) == len(seen)
        assert len({r["sessionId"] for r in seen.values()}) == len(seen)
        (root / "cases.json").write_text(json.dumps(observations))
    finally:
        await resident.close()


async def unattended(root):
    from aw_sdk import AwError
    from aw_sdk.claude import ResidentClaude

    worker = ResidentClaude(endpoint=str(root / "s/aw.sock"), target="app", config=str(root / "aw.json"))
    try:
        await worker.instance.connect()
    except AwError as error:
        assert str(error) == "binding_preflight", error
    else:
        raise AssertionError("unattended worker admitted an approval requirement")
    finally:
        await worker.close()


def run(root, aw, event, environment):
    config = root / "aw.json"
    doc = json.loads((AW_ROOT / "sdk/tests/fixtures/deployment.json").read_text())["configuration"]
    spec = doc["spec"]
    spec["daemon"].update(state_dir=str(root / "s"), startup="on_demand")
    spec["agents"]["app"] = {"adapter": "claude-sdk", "argv": [sys.executable, __file__]}
    hook = {"enabled": True, "required": True, "approval_timeout_ms": 3000, "steps": []}
    spec["events"] = {event: hook}
    if event == "tool.before":
        hook["steps"] = [{"id": "confirm", "provider": "p", "operation": "confirm",
                          "effects": ["ask"], "on_error": "block"}]
        spec["providers"] = {"p": {"protocol": "aw-provider/v1alpha2", "transport": {
            "type": "stdio", "location": "agent", "argv": [sys.executable, __file__, "--provider"]},
            "timeout_ms": 3000, "max_output_bytes": 4096, "config": {}}}
    config.write_text(json.dumps(doc))
    config.chmod(0o600)

    def command(*args):
        return json.loads(subprocess.check_output([aw, *args, "--config", config], timeout=15))

    descriptor = root / "descriptor"
    descriptor.write_text(json.dumps(command("config", "descriptor", "--agent", "app",
                                             "--profile", "claude-resident-approvals")))
    descriptor.chmod(0o400)
    unattended = subprocess.run([aw, "config", "descriptor", "--agent", "app", "--profile",
                                 "claude-resident-hooks", "--config", config], capture_output=True, timeout=10)
    assert unattended.returncode and b"policy admission rejected" in unattended.stderr, unattended
    env = {**environment, "HOME": str(root), "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    with (root / "stderr.log").open("w") as log, subprocess.Popen(
        [sys.executable, __file__, "--worker", root, "--event", event], cwd=root,
        env=env, stderr=log, start_new_session=True,
    ) as process:
        try:
            attach_claude_worker(process, aw, config, root, env)
            assert process.wait(timeout=150) == 0, (root / "stderr.log").read_text()
            subprocess.run([sys.executable, __file__, "--unattended", str(root)], cwd=root,
                           env=env, check=True, start_new_session=True, timeout=15)
            status = command("service", "status")["result"]
            assert status["bindings"] == status["events"] == status["resources"]["usage"]["invocations"] == 0
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            command("service", "stop")
    deadline = time.monotonic() + 5
    while (root / "s/aw.sock").exists():
        assert time.monotonic() < deadline, "AW socket survived service shutdown"
        time.sleep(0.02)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--aw", type=Path)
    parser.add_argument("--output", type=Path, required=False)
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--unattended", type=Path)
    parser.add_argument("--event", choices=["permission.request", "tool.before"])
    args = parser.parse_args()
    if args.unattended:
        asyncio.run(unattended(args.unattended))
    elif args.worker:
        asyncio.run(worker(args.worker, args.event))
    else:
        with tempfile.TemporaryDirectory(prefix="aw-ca-") as directory:
            root = Path(directory)
            output = (args.output or root).resolve()
            output.mkdir(parents=True, exist_ok=True)
            environment = dict(os.environ)
            prepare_claude_wheel(AW_ROOT / "tests/fixtures/resident", root, environment, output)
            completed = []
            for item in ([args.event] if args.event else ["permission.request", "tool.before"]):
                case_dir = root / item
                case_dir.mkdir(mode=0o700)
                run(case_dir, args.aw.resolve(), item, environment)
                completed.extend(json.loads((case_dir / "cases.json").read_text()))
            (output / "result.json").write_text(json.dumps({"cases": completed, "passed": True}))
