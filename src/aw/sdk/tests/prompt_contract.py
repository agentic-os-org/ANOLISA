"""Exercise the standalone prompt owner with an installed SDK and real Service."""

import json
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from trusted_identity import document, service

EXAMPLE = Path(__file__).resolve().parents[1] / "python/examples/observe_prompt.py"

# Hold the second reply after recording the request so an early ACK is observable.
PROVIDER = r"""import json, sys, time
from pathlib import Path
root = Path(sys.argv[1])
request = json.load(sys.stdin)
reply = {key: request[key] for key in ("api_version", "request_id")}
reply["status"] = "ok"
if request["method"] == "describe":
    reply["operations"] = [{"name": "record", "effects": ["observe"],
                            "events": ["tool.before", "session.start", "session.end"]}]
elif request["method"] == "invoke":
    with (root / "calls").open("a") as log:
        log.write(json.dumps(request) + "\n")
    if request["event"].get("tool", {}).get("call_id") == "second":
        (root / "pending").touch()
        deadline = time.monotonic() + 3
        while not (root / "release").exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
    reply.update(effects=[], input_digest=request["input_digest"])
json.dump(reply, sys.stdout)
"""

# The synthetic CLI invokes the same capture command that native Hooks run.
CALLBACKS = r"""import json, os, subprocess, sys, time
from pathlib import Path
assert sys.argv[1:] == ["-p", "one prompt"]
if "AW_PROMPT_OBSERVER" not in os.environ:
    assert not json.loads(os.environ["CALLBACKS"])
    with Path("launches").open("a") as record:
        record.write("x")
else:
    Path("endpoint").write_text(os.environ["AW_PROMPT_OBSERVER"].split(":", 2)[2])
for event, expected in json.loads(os.environ["CALLBACKS"]):
    command = [sys.executable, "-I", "-S", os.environ["EXAMPLE"], "capture"]
    if event.get("tool_call_id") == "second":
        with subprocess.Popen(command, stdin=subprocess.PIPE, text=True) as capture:
            capture.stdin.write(json.dumps(event))
            capture.stdin.close()
            deadline = time.monotonic() + 5
            while not Path("pending").exists():
                assert capture.poll() is None and time.monotonic() < deadline
                time.sleep(0.01)
            try:
                capture.wait(timeout=0.1)
                raise AssertionError("Capture exited before the Provider replied")
            except subprocess.TimeoutExpired:
                Path("release").touch()
            assert capture.wait(timeout=5) == expected
        continue
    result = subprocess.run(
        command, input=json.dumps(event), text=True, capture_output=True, timeout=12,
    )
    assert result.returncode == expected, (result.returncode, result.stderr)
    assert not result.stdout and "private" not in result.stderr
"""

CLI = CALLBACKS + 'print("native output")\nsys.exit(7)\n'


def command(root: Path, endpoint: Path, host: str, source: str = CLI) -> list[str]:
    executable = root / host
    executable.write_text(f"#!{sys.executable}\n" + source)
    executable.chmod(0o700)
    return [sys.executable, str(EXAMPLE), str(endpoint), host, "one prompt"]


def environment(root: Path, env: dict, callbacks: list) -> dict:
    return dict(
        env,
        PATH=f"{root}:{env['PATH']}",
        CALLBACKS=json.dumps(callbacks),
        EXAMPLE=str(EXAMPLE),
    )


def run(root: Path, endpoint: Path, env: dict, host: str, callbacks: list) -> None:
    outcome = subprocess.run(
        command(root, endpoint, host),
        cwd=root,
        check=False,
        env=environment(root, env, callbacks),
        text=True,
        capture_output=True,
        timeout=25,
    )
    assert outcome.returncode == 7, outcome.stderr
    assert outcome.stdout == "native output\n"
    assert "private" not in outcome.stderr
    if callbacks:
        assert not Path((root / "endpoint").read_text()).parent.exists()
    else:
        assert (root / "launches").read_text() == "x"
        assert "AW" in outcome.stderr
    if any(expected == 1 for _, expected in callbacks):
        assert "AW" in outcome.stderr


def check_prompt(binary: str, root: Path, env: dict[str, str]) -> None:
    root.mkdir(mode=0o700)
    config = document(root)
    spec = config["spec"]
    spec["agents"] = {"app": {"adapter": "sdk", "argv": ["/bin/true"]}}
    provider = spec["providers"]["provider-a"]
    spec["providers"] = {"provider-a": provider}
    script = root / "observer.py"
    script.write_text(PROVIDER)
    provider["transport"]["argv"] = [sys.executable, str(script), str(root)]
    kimi = {
        "hook_event_name": "PreToolUse",
        "client_type": "kimi_code_cli",
        "session_id": "native",
        "tool_name": "Read",
        "tool_call_id": "first",
        "tool_input": {"path": "sample.txt"},
        "session_title": "private",
    }
    agy = {
        "hookEventName": "PreToolUse",
        "conversationId": "native",
        "toolCall": {
            "id": "first",
            "name": "read_file",
            "args": {"Path": "sample.txt"},
        },
        "lastUserInput": "private",
    }
    with service(binary, root, config) as (endpoint, _, _):
        run(
            root,
            endpoint,
            env,
            "kimi",
            [
                ({**kimi, "session_id": "bad\nsession"}, 1),
                ({**kimi, "tool_call_id": "bad\x7fid", "session_id": "other"}, 1),
                (kimi, 0),
                (kimi, 1),
                ({**kimi, "tool_name": "Other"}, 1),
                ({**kimi, "session_id": "other", "tool_call_id": "new"}, 1),
                ({**kimi, "tool_call_id": "second"}, 0),
            ],
        )
        run(root, endpoint, env, "agy", [(agy, 0)])
        long_dir = root / ("a" * 100)
        long_dir.mkdir()
        run(
            root,
            endpoint,
            dict(env, TMPDIR=str(long_dir), AW_PROMPT_OBSERVER="stale"),
            "kimi",
            [],
        )
        assert not list(long_dir.iterdir())
        cancel(root, endpoint, env, PARTIAL, [])
    contents = (root / "calls").read_text()
    assert "private" not in contents
    requests = [json.loads(line) for line in contents.splitlines()]
    assert [r["event"]["tool"]["call_id"] for r in requests] == [
        "first",
        "second",
        "first",
    ]
    ids = [r["identity"]["instance"]["instance_id"] for r in requests]
    assert ids[0] == ids[1] and ids[1] != ids[2]
    assert all(r["allowed_effects"] == ["observe"] for r in requests)

    run(root, endpoint, env, "kimi", [(kimi, 1)])
    assert (root / "calls").read_text() == contents
    with ExitStack() as stack:
        interrupted = root / "interrupt"
        interrupted.mkdir(mode=0o700)
        endpoint, _, _ = stack.enter_context(service(binary, interrupted, config))
        cancel(root, endpoint, env, INTERRUPT, [(kimi, 0)], stack)
    assert len((root / "calls").read_text().splitlines()) == len(requests) + 1

    sessions = root / "session"
    sessions.mkdir(mode=0o700)
    route = spec["events"]["tool.before"]
    spec["events"] = {"session.start": route, "session.end": route}
    start = {"session_id": "native", "hook_event_name": "SessionStart"}
    end = {**start, "hook_event_name": "SessionEnd", "reason": "exit"}
    with service(binary, sessions, config) as (endpoint, _, _):
        run(
            root,
            endpoint,
            env,
            "gemini",
            [(start, 0), ({**end, "reason": "bad\x85reason"}, 1), (end, 0)],
        )
    contents = (root / "calls").read_text()
    events = [json.loads(line)["event"] for line in contents.splitlines()[-2:]]
    assert [e["name"] for e in events] == ["session.start", "session.end"]
    assert events[1]["native"]["reason"] == "exit"

    rejected = root / "control"
    rejected.mkdir(mode=0o700)
    spec["events"] = {"tool.before": route}
    route["steps"][0]["on_error"] = "block"
    with service(binary, rejected, config) as (endpoint, _, _):
        run(root, endpoint, env, "kimi", [(kimi, 1)])
    assert (root / "calls").read_text() == contents


PARTIAL = r"""import os, socket, time
from pathlib import Path
path = os.environ["AW_PROMPT_OBSERVER"].split(":", 2)[2]
with socket.socket(socket.AF_UNIX) as partial:
    partial.connect(path)
    partial.sendall(b"\x00")
    with socket.socket(socket.AF_UNIX) as invalid:
        invalid.settimeout(5)
        invalid.connect(path)
        invalid.sendall(b"\x00\x00\x00\x01[")
        invalid.shutdown(socket.SHUT_WR)
        assert not invalid.recv(1)
    Path("waiting").write_text(path)
    time.sleep(20)
"""

INTERRUPT = (
    CALLBACKS
    + r"""
helper = subprocess.Popen(
    [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(12)"],
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
)
assert helper.stdout.readline() == b"ready\n"
Path("helper").write_text(str(helper.pid))
Path("waiting").write_text(Path("endpoint").read_text())
time.sleep(8)
sys.exit(7)
"""
)


def cancel(
    root: Path,
    endpoint: Path,
    env: dict,
    source: str,
    callbacks: list,
    stack: ExitStack | None = None,
) -> None:
    """Cancellation must survive a lost Service and drain the owned process group."""
    marker = root / "waiting"
    marker.unlink(missing_ok=True)
    with subprocess.Popen(
        command(root, endpoint, "kimi", source),
        cwd=root,
        env=environment(root, env, callbacks),
        stderr=subprocess.PIPE,
        text=True,
    ) as owner:
        try:
            deadline = time.monotonic() + 10
            while (
                not marker.exists()
                and owner.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert marker.exists()
            if stack is not None:
                stack.close()
            owner.terminate()
            _, stderr = owner.communicate(timeout=5)
            assert owner.returncode == 143, stderr
            assert "Traceback" not in stderr and "never retrieved" not in stderr
            assert not Path(marker.read_text()).parent.exists()
            if stack is not None:
                stat = Path("/proc") / (root / "helper").read_text() / "stat"
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    try:
                        if stat.read_bytes().rsplit(b") ", 1)[1].split()[0] == b"Z":
                            break
                    except FileNotFoundError:
                        break
                    time.sleep(0.01)
                else:
                    raise AssertionError("A helper survived group termination")
        finally:
            if owner.poll() is None:
                owner.kill()
                owner.wait(timeout=3)
