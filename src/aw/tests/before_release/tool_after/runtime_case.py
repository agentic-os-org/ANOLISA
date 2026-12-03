import json
import os
import signal
import subprocess
import time
import uuid
from pathlib import Path

OUTPUT = Path("/evidence")
STATE = Path("/run/fixture/aw")
SOCKET = Path("/run/agent-sec-core/daemon.sock")


def save(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def cmd(arguments, cwd=None, env=None, timeout=45, check=True):
    result = subprocess.run(
        [str(arg) for arg in arguments],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and result.returncode:
        raise RuntimeError(
            f"{arguments[0]} {arguments[1:3]} exit {result.returncode}: {result.stderr[-3000:]}"
        )
    return result


def wait(predicate, seconds, description):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if value := predicate():
            return value
        time.sleep(0.02)
    raise TimeoutError(description)


def terminate(child):
    if child.poll() is None:
        os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=4)


def backend():
    SOCKET.parent.mkdir(parents=True, exist_ok=True)
    SOCKET.unlink(missing_ok=True)
    with (OUTPUT / "sec-core.log").open("a") as output:
        child = subprocess.Popen(
            ["/usr/bin/agent-sec-daemon", "serve", "--socket", str(SOCKET)],
            stdout=output,
            stderr=output,
            start_new_session=True,
        )
    try:
        wait(
            lambda: child.poll() is not None or SOCKET.is_socket(),
            10,
            "agent-sec-daemon socket",
        )
        if child.poll() is not None:
            raise RuntimeError(f"agent-sec-daemon exited with {child.returncode}")
        return child
    except BaseException:
        terminate(child)
        raise


def audit():
    for file in STATE.rglob("*.jsonl"):
        tool = None
        lines = file.read_text().split("\n")
        for line in lines[:-1]:
            row = json.loads(line).get("record", {})
            if plan := row.get("plan"):
                tool = plan.get("event", {}).get("tool", {}).get("native_name")
            if row.get("kind") == "provider":
                call = row.get("call", {})
                yield {
                    "step": call.get("step_id"),
                    "provider": call.get("provider"),
                    "status": row.get("status"),
                    "failure": row.get("failure"),
                    "tool": tool,
                }


def gateway_turn(ws, work, url, model):
    sid = str(uuid.uuid4())

    def rpc(method, **params):
        identifier = str(uuid.uuid4())
        ws.send(
            json.dumps(
                {"jsonrpc": "2.0", "id": identifier, "method": method, "params": params}
            )
        )
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            reply = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
            if reply.get("id") == identifier:
                if "error" in reply:
                    raise RuntimeError(f"Hermes {method}: {reply['error']}")
                return reply["result"]
        raise TimeoutError(method)

    session = rpc(
        "session.create",
        request_id=sid,
        source="cli",
        cwd=str(work),
        model=model,
        provider="custom",
        base_url=url,
        api_key="fixture-loopback-only",
        toolsets=["terminal"],
        ignore_rules=True,
    )
    rpc(
        "prompt.submit",
        session_id=session["session_id"],
        input_id=str(uuid.uuid4()),
        text="Use the terminal tool once, then reply DONE.",
    )
    return session["session_id"]
