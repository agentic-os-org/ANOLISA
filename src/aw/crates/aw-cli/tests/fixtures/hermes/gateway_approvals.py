"""Model-driven approval acceptance for the frozen Hermes Gateway SDK."""
import asyncio
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
import uuid

CASES = ("allow", "reject", "cancel", "expire", "rounded", "native-denied", "pair", "native-cancel", "native-expire", "rounds", "other")


def inputs(case, work):
    command = f"printf '{case}\\n' >> effects"
    if case in {"pair", "native-cancel", "native-expire"}:
        command = "chmod 666 fixture && " + command
    for index in range(2 if case in {"pair", "rounds"} else 1):
        args = {"command": command, "timeout": 10 + index, "序号": 9007199254740993, "比例": 1000.5}
        if case not in {"allow", "reject"}:
            args["workdir"] = str(work / "child" if case == "other" else work)
        raw = json.dumps(args, ensure_ascii=False)
        call = "shared-id" if case in ("allow", "reject") else f"{case}-{index}"
        if case == "rounds":
            # Hermes hashes parallel provider IDs after checking history for duplicates.
            call = "call_" + hashlib.sha256(f"chatcmpl-tool-{index}".encode()).hexdigest()[:12]
        yield call, raw.replace("1000.5", "1.0000000000000001") if case == "rounded" else raw


def model_calls(request, work):
    prompt = next(m["content"] for m in reversed(request["messages"]) if m.get("role") == "user")
    case = next(case for case in CASES if f"AW_CASE_{case}." in str(prompt))
    return [{"index": i, "id": f"chatcmpl-tool-{i}" if case == "rounds" else call, "type": "function",
             "function": {"name": "terminal", "arguments": raw}}
            for i, (call, raw) in enumerate(inputs(case, work))]


def configure(config):
    config["spec"]["daemon"]["startup"] = "on_demand"
    events = {"tool.before": [{"id": "confirm", "provider": "policy", "operation": "confirm",
                               "effects": ["ask"], "on_error": "block"}], "permission.request": []}
    events["tool.before"].append({"id": "observe", "provider": "policy", "operation": "check",
                                  "effects": ["observe"], "on_error": "report"})
    config["spec"]["events"] = {name: {"enabled": True, "required": True, "match": {"tools": ["native:hermes:terminal"]},
                                      "approval_timeout_ms": 2500, "steps": steps}
                               for name, steps in events.items()}


async def worker(root, output):
    from sdk_gateway_live import serve

    both = asyncio.Event()
    pending_sessions = set()

    async def present(request, cancel):
        with (output / "presenter.jsonl").open("a") as stream:
            stream.write(json.dumps(request, ensure_ascii=False) + "\n")
        call = request["toolCall"]["toolCallId"]
        if call == "shared-id":
            pending_sessions.add(request["sessionId"])
            if len(pending_sessions) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 3)
            rejected = "reject" in json.loads(request["toolCall"]["rawInputJson"])["command"]
            return "reject_once" if rejected else "allow_once"
        if call in {"expire-0", "native-expire-0"}:
            await cancel.wait()
            return "allow_once"
        if call in {"cancel-0", "native-cancel-0"}:
            return "cancelled"
        return "reject_once" if call in {"reject-0", "pair-1"} else "allow_once"

    await serve(root, on_approval_requested=present)


def exercise(aw, root, work, config, output, env, requests, model_url):
    import websockets

    output = output.resolve()
    presented = output / "presenter.jsonl"
    presented.write_text("")
    (work / "fixture").touch()
    (work / "child").mkdir()
    def cli(*args, check=True):
        return subprocess.run([aw, *args], cwd=work, env=env, capture_output=True,
                              text=True, timeout=60, check=check)

    descriptor = cli("config", "descriptor", "--config", config, "--agent", "hermes",
                     "--profile", "hermes-gateway-approvals")
    (root / "descriptor.json").write_text(descriptor.stdout)
    unattended = cli("run", "--config", config, "--agent", "hermes", "--native-profile",
                     root / "profile", "--", "--query", "unused", check=False)
    (output / "unattended.log").write_text(unattended.stderr)
    assert unattended.returncode and "admission" in unattended.stderr.lower(), unattended.stderr

    async def drive():
        worker_process = await asyncio.create_subprocess_exec(
            sys.executable, __file__, str(root), str(output), cwd=work, env=env,
            stdin=-1, stdout=-1, stderr=log)
        try:
            while line := await worker_process.stdout.readline():
                if line.startswith(b"ws://"):
                    break
            else:
                raise AssertionError("Hermes Gateway did not publish its websocket")
            await asyncio.to_thread(cli, "connect", "--config", config, "--sdk-pid",
                                    str(worker_process.pid), "--timeout-ms", "30000")
            async with websockets.connect(line.decode().strip(), proxy=None) as ws:
                async def submit(case):
                    async def rpc(method, **params):
                        key = str(uuid.uuid4())
                        await ws.send(json.dumps(dict(jsonrpc="2.0", id=key, method=method, params=params)))
                        while True:
                            reply = json.loads(await ws.recv())
                            if reply.get("id") == key:
                                return reply["result"]
                    session = await rpc("session.create", request_id=str(uuid.uuid4()), source="cli",
                                        cwd=str(work), model="aw-gateway-fixture", provider="custom",
                                        base_url=model_url, api_key="fixture", toolsets=["terminal"], ignore_rules=True)
                    await rpc("prompt.submit", session_id=session["session_id"], input_id=str(uuid.uuid4()),
                              text=f"AW_CASE_{case}. Use the terminal.")
                    return session["session_id"]

                sessions = {}
                for case in CASES:
                    sessions[case] = await submit(case)
                    if case not in {"allow", "other"}:
                        count = 2 if case == "rounds" else 1
                        async with asyncio.timeout(50):
                            while sum(row["case"] == case and bool(row["results"]) for row in requests) < count:
                                await asyncio.sleep(.05)
                async with asyncio.timeout(50):
                    while {row["case"] for row in requests if row["results"]} != set(CASES):
                        await asyncio.sleep(.05)
            rows = [json.loads(line) for line in presented.read_text().splitlines()]
            expected = Counter()
            for case in CASES:
                if case == "rounded":
                    continue
                event = "permission.request" if case in {"pair", "native-cancel", "native-expire"} else "tool.before"
                cwd = str(work / "child" if case == "other" else work)
                for call, raw in inputs(case, work):
                    expected[sessions[case], event, call, raw, cwd] = 2 if case == "rounds" else 1
            assert len(rows) == len({row["requestId"] for row in rows}), rows
            observed = Counter()
            for row in rows:
                tool = row["toolCall"]
                assert row.get("reason") and tool["name"] == "terminal", row
                observed[row["sessionId"], row["event"], tool["toolCallId"], tool["rawInputJson"], tool["cwd"]] += 1
            assert observed == expected, (observed, expected)
            assert sorted((work / "effects").read_text().splitlines()) == ["allow", "pair"] + ["rounds"] * 4
            assert (work / "child/effects").read_text().splitlines() == ["other"]
        finally:
            (output / "model-requests.json").write_text(json.dumps(requests, indent=2))
            worker_process.stdin.close()
            try:
                await asyncio.wait_for(worker_process.wait(), 20)
            except TimeoutError:
                worker_process.kill()
                await worker_process.wait()
                raise
        assert worker_process.returncode == 0

    with (output / "worker.log").open("w") as log:
        try:
            asyncio.run(asyncio.wait_for(drive(), 220))
        finally:
            if (root / "state/aw.sock").is_socket():
                cli("service", "stop", "--config", config)
                deadline = time.monotonic() + 6
                while (root / "state/aw.sock").exists() and time.monotonic() < deadline:
                    time.sleep(.05)
    assert not (root / "state/aw.sock").exists()
    (output / "result.json").write_text(json.dumps({"status": "passed", "cases": list(CASES)}))


if __name__ == "__main__":
    asyncio.run(worker(Path(sys.argv[1]), Path(sys.argv[2])))
