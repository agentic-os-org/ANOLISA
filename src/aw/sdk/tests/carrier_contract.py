"""Check Linux thread attribution in two private PID namespaces.

Run python3 src/aw/sdk/tests/carrier_contract.py AW_BINARY SECURITY_PROVIDER
with util-linux unshare, permission to create user and PID namespaces, a C
compiler and Node headers. Each namespace runs its own AW service and real
Provider. Private files model the two mappings. This tests the SDK ABI only.
"""

import asyncio
from contextlib import AsyncExitStack, ExitStack, contextmanager
import json
import os
from pathlib import Path
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading

from trusted_identity import service, VERSION

SDK = Path(__file__).resolve().parents[1]
SCRIPT = Path(__file__).resolve()
EMPTY_TABLE = bytes(1024 * 16)


def config(root, provider):
    bind = {"id": "bind", "provider": "security", "operation": "bind_session",
            "effects": ["observe"], "on_error": "report"}
    return {
        "apiVersion": "aw/v1alpha1", "kind": "AWConfiguration", "metadata": {"name": "carrier"},
        "spec": {
            "daemon": {"startup": "external", "endpoint": "auto", "state_dir": str(root / "state")},
            "execution": {"guarantee": "native_hook", "default_event_budget_ms": 5000},
            "audit": {"enabled": True, "payload": "metadata_only"},
            "agents": {"app": {"adapter": "sdk", "argv": ["/bin/true"]}},
            "providers": {"security": {
                "protocol": VERSION, "timeout_ms": 3000, "max_output_bytes": 4096,
                "transport": {"type": "stdio", "location": "agent",
                              "argv": [provider, "--transport", "daemon", "--socket", "/unused.sock"]},
                "config": {"version": 1, "mode": "observe", "session": {"registry_path": str(root / "registry")}},
            }},
            "events": {name: {"enabled": True, "required": True, "steps": [bind]}
                       for name in ("session.start", "session.end")},
        },
    }


def checkpoint(session):
    print(json.dumps([threading.get_native_id(), os.stat("/proc/self/ns/pid").st_ino, session]), flush=True)
    assert sys.stdin.buffer.read(1) == b"\x01"


async def python_worker(*, replacement):
    from aw_sdk import AwError, Instance
    from aw_sdk.tid_carrier import SessionSlotResolver, TidCarrier

    events = {name: ["observe"] for name in ("session.start", "session.end")}
    instance = Instance(
        endpoint=str(Path("state/io.sock").resolve()), target="app", availability="required",
        capabilities=dict(adapter="sdk", version="aw-hook-source/v1", entrypoint="application", events=events),
        install=lambda routes: all(hook["event"] in events for hook in routes["hooks"]),
    )
    async with AsyncExitStack() as stack:
        stack.push_async_callback(instance.close)
        assert await instance.connect()
        carrier = TidCarrier.from_mmap_file(Path("table").resolve(), SessionSlotResolver(Path("registry").resolve()))
        stack.callback(carrier.close)

        def write(value):
            with open("result", "a") as output:
                output.write(value)
            checkpoint(value)

        def reject(task, session, code="tid_carrier_session_unbound"):
            try:
                carrier.run_tool(task, session, session, write, session)
            except AwError as error:
                assert error.code == code, error
            else:
                raise AssertionError("retired session ran a tool")

        if replacement:
            task = await stack.enter_async_context(await instance.task())
            reject(task, "b")
            binding = dict(session_id="b", session_epoch="new")
            await task.emit("session.start", binding)
            reject(task, "b", "tid_carrier_binding_mismatch")

            async def unrelated():
                checkpoint(None)

            async def resume_write(other):
                checkpoint("b")
                await other
                write("b")

            # Create the unrelated task outside the tool's execution context.
            other = asyncio.create_task(unrelated())
            await carrier.run_tool(task, "b", "new", resume_write, other)
            checkpoint(None)
            await task.emit("session.end", dict(binding, reason="completed"))
            return

        tasks = {}
        for session in ("a", "b"):
            task = await stack.enter_async_context(await instance.task())
            tasks[session] = task
            await task.emit("session.start", dict(session_id=session, session_epoch=session))

        for session, task in tasks.items():
            carrier.run_tool(task, session, session, write, session)
            checkpoint(None)
            await task.emit("session.end", dict(session_id=session, session_epoch=session, reason="completed"))
            reject(task, session)


def run_namespace(binary, provider):
    root = Path.cwd()
    (root / "state").mkdir(mode=0o700)
    with service(binary, root, config(root, provider)):
        if root.name == "node":
            subprocess.run(["node", "carrier_worker.mjs"], check=True, timeout=40)
            return
        for role in ("python", "replacement"):
            assert (root / "table").read_bytes() == EMPTY_TABLE
            subprocess.run([sys.executable, "-B", str(SCRIPT), role], check=True, timeout=40)


@contextmanager
def worker(root, binary, provider):
    child = subprocess.Popen(
        ["unshare", "--map-root-user", "--pid", "--fork", "--mount-proc", "--kill-child",
         sys.executable, "-B", str(SCRIPT), "namespace", binary, provider],
        cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True,
        env={**os.environ, "PYTHONPATH": str(SDK / "python/src")},
    )
    try:
        yield child
        assert child.wait(timeout=15) == 0
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)
        child.stdout.close()
        child.stdin.close()


def observe(directory, child, session):
    if not select.select([child.stdout], [], [], 15)[0]:
        raise TimeoutError(directory.name)
    line = child.stdout.readline()
    assert line, f"{directory.name} exited before checkpoint"
    tid, namespace, observed = json.loads(line)
    assert observed == session
    owner, state = struct.unpack_from("=QQ", (directory / "table").read_bytes(), tid % 1024 * 16)
    if session:
        rows = json.loads((directory / "registry").read_text())["sessions"]
        row, = (v for k, v in rows.items() if k.endswith("\0" + session) and v["active"])
        assert owner == (tid << 32) | tid
        assert state == (row["slot"] << 32) | 1
    else:
        assert state == 0
    return tid, namespace


def advance(child):
    child.stdin.write(b"\x01")
    child.stdin.flush()


def run(binary, provider):
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        node = root / "node"
        node.mkdir(mode=0o700)
        shutil.copy(SCRIPT.with_name("carrier_worker.mjs"), node)
        subprocess.run(["node", SDK / "typescript/scripts/build.mjs", node / "dist"], check=True, timeout=20)
        include = Path(shutil.which("node")).resolve().parents[1] / "include/node"
        subprocess.run(["cc", "-shared", "-fPIC", f"-I{include}", "-I/usr/include/node",
                        "tid-carrier.c", "-o", "tid-carrier.node"], cwd=node / "dist", check=True, timeout=20)
        python = root / "python"
        python.mkdir(mode=0o700)
        for directory in (python, node):
            table = directory / "table"
            table.touch(mode=0o600)
            table.write_bytes(EMPTY_TABLE)
        py = stack.enter_context(worker(python, binary, provider))
        js = stack.enter_context(worker(node, binary, provider))

        # Both workers hold the same local TID at the same time, in opposite sessions.
        for left, right in (("a", "b"), (None, None), ("b", "a"), (None, None)):
            tid, namespace = observe(python, py, left)
            js_tid, js_namespace = observe(node, js, right)
            assert namespace != js_namespace and tid == js_tid
            print(f"Namespaces {namespace}, {js_namespace}, local TID {tid}, Python {left}, Node {right}")
            advance(py)
            advance(js)

        # The replacement reuses the registry and session ID in the same namespace.
        new_tid, new_namespace = observe(python, py, "b")
        assert new_namespace == namespace and new_tid != tid
        rows = json.loads((python / "registry").read_text())["sessions"]
        epochs = {row["session_epoch"]: row for row in rows.values()}
        old, new = epochs["b"], epochs["new"]
        assert not old["active"] and new["active"] and old["instance_id"] != new["instance_id"]
        print(f"Replacement {old['instance_id']} -> {new['instance_id']}, local TID {new_tid}")
        for phase, session in (("unrelated", None), ("resumed", "b"), ("returned", None)):
            advance(py)
            assert observe(python, py, session) == (new_tid, namespace)
            print(f"Python {phase}, local TID {new_tid}, session {session}")
        advance(py)

        # Both children must check retirement and exit before the final read.
        stack.close()
        for directory in (python, node):
            assert (directory / "table").read_bytes() == EMPTY_TABLE, directory.name
        assert (python / "result").read_text() == "abb"
        assert (node / "result").read_text() == "ba"


if __name__ == "__main__":
    if not __debug__:
        sys.exit("Run the test with Python assertions enabled")
    if sys.argv[1] == "namespace":
        run_namespace(*sys.argv[2:])
    elif sys.argv[1] in ("python", "replacement"):
        asyncio.run(python_worker(replacement=sys.argv[1] == "replacement"))
    else:
        run(*(str(Path(path).resolve()) for path in sys.argv[1:]))
