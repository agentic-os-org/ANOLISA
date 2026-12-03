import json
import os
import shutil
import signal
import subprocess
import tempfile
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


def prepare_codex_hooks(trust_hooks, exe, env, home, out, expected):
    """Keep the hook path stable while isolating Codex inventory state."""
    with tempfile.TemporaryDirectory(dir=home.parent) as tmp:
        root = Path(tmp)
        clean = root / "clean"
        shutil.copytree(home, clean, symlinks=True)
        workspace = root / "work"
        workspace.mkdir()
        try:
            trust_hooks(
                exe, workspace, dict(env, HOME=str(root)), home, out, expected=expected
            )
            shutil.copyfile(home / "config.toml", clean / "config.toml")
        finally:
            home.rename(root / "inventory")
            clean.rename(home)


def gateway_turn(ws, work, url, model, startup):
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
    if not session["session_id"]:
        raise RuntimeError("Missing Hermes session")
    if startup.measuring:
        startup.session()
        return
    rpc(
        "prompt.submit",
        session_id=session["session_id"],
        input_id=str(uuid.uuid4()),
        text="Use the terminal tool once, then reply DONE.",
    )
    return session["session_id"]


class Startup:
    """Measure from application launch through its first usable session."""

    def __init__(self, case):
        self.managed = case != "native"
        self.measuring = case in ("native", "aw")
        self.session_time = None

    def start(self):
        self.launch = time.monotonic_ns()

    def ready(self, pid, cwd, env, before_attach=None):
        self.application = time.monotonic_ns()
        self.attach_start = self.application
        if self.managed and before_attach is not None:
            before_attach()
            self.attach_start = time.monotonic_ns()
        if self.managed:
            result = cmd(
                [
                    "aw",
                    "connect",
                    "--config",
                    env["AW_CONFIG"],
                    "--sdk-pid",
                    pid,
                    "--timeout-ms",
                    "30000",
                ],
                cwd,
                env,
            )
            if json.loads(result.stdout)["result"]["state"] != "completed":
                raise RuntimeError("AW attachment did not complete")
        self.attached = time.monotonic_ns()

    def session(self):
        if self.session_time is None:
            self.session_time = time.monotonic_ns()

    def report(self):
        if self.session_time is None or self.session_time < self.attached:
            raise RuntimeError("Missing first session after application readiness")
        return {
            "ready_ms": (self.application - self.launch) / 1e6,
            "pre_attach_wait_ms": (self.attach_start - self.application) / 1e6,
            "attach_ms": (self.attached - self.attach_start) / 1e6
            if self.managed
            else None,
            "session_ms": (self.session_time - self.launch) / 1e6,
        }
