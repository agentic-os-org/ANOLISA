"""Exercise the AW shell CLI with the anonymous output sockets used by Pi."""

import json
import os
import select
import signal
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path


def check_socket_stdio(cli: Path, endpoint: Path, work: Path) -> None:
    """Check both output channels and cancel with a connected, stalled reader."""
    inputs = work / "streams"
    inputs.mkdir()
    payload = bytes(range(256)) * 128
    (inputs / "a").write_bytes(payload)
    # cat emits the file to stdout and one diagnostic per directory to stderr.
    directory = "b" * 200
    (inputs / directory).mkdir()
    repeats = 96
    command = "cat" + " streams/*" * repeats
    sandbox = [str(cli), "--socket", str(endpoint), "sandbox"]
    for cancel in (False, True):
        prepared = subprocess.run(
            [*sandbox, "prepare-shell"],
            input=json.dumps(
                {
                    "command": command,
                    "cwd": str(work),
                    "agent_type": "codex",  # Selected by the fixture's Cedar policy.
                    "invocation_id": sha256(
                        f"stdio-cancel-{cancel}".encode()
                    ).hexdigest(),
                }
            ),
            capture_output=True,
            check=False,
            text=True,
            timeout=20,
            cwd=work,
        )
        assert prepared.returncode == 0, prepared.stderr
        decision = json.loads(prepared.stdout)["decision_id"]
        stdout, child_out = socket.socketpair()
        stderr, child_err = socket.socketpair()
        with stdout, stderr, child_out, child_err:
            for stream in (child_out, child_err):
                stream.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            for stream in (stdout, stderr):
                stream.settimeout(15)
            child = subprocess.Popen(
                [*sandbox, "execute-shell", decision],
                cwd=work,
                env=os.environ | {"LC_ALL": "C"},
                stdin=subprocess.DEVNULL,
                stdout=child_out,
                stderr=child_err,
            )
            child_err.close()
            try:
                if cancel:
                    # Wait for actual target bytes, then leave both peers open and
                    # unread. The output cannot fit in their bounded socket buffers.
                    assert stdout.recv(1, socket.MSG_PEEK) == payload[:1]
                    deadline = time.monotonic() + 5
                    while select.select([], [child_out], [], 0)[1]:
                        assert time.monotonic() < deadline, "stdout never filled"
                        time.sleep(0.01)
                    child_out.close()
                    child.terminate()
                    assert child.wait(timeout=5) == -signal.SIGTERM
                    # EOF proves no surviving process holds either write endpoint.
                    with stdout.makefile("rb") as out, stderr.makefile("rb") as err:
                        assert len(out.read()) < len(payload) * repeats
                        err.read()
                else:
                    child_out.close()
                    with (
                        stdout.makefile("rb") as out,
                        stderr.makefile("rb") as err,
                        ThreadPoolExecutor(max_workers=2) as readers,
                    ):
                        output = readers.submit(out.read)
                        diagnostics = readers.submit(err.read)
                        assert child.wait(timeout=20) == 1
                        assert output.result() == payload * repeats
                        assert diagnostics.result().count(directory.encode()) == repeats
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
