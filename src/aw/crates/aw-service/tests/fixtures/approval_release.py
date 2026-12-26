"""Record the requests seen by an approval Provider on its normal stdio channel."""

import json
from pathlib import Path
import sys
import time

mode = sys.argv[1]
request = json.load(sys.stdin)
reply = {"api_version": request["api_version"], "request_id": request["request_id"], "status": "ok"}
with Path("requests.jsonl").open("a") as log:
    log.write(json.dumps(request) + "\n")

if request["method"] == "describe":
    if mode != "legacy":
        reply["approval_release"] = True
    reply["operations"] = [
        {"name": "confirm", "events": ["tool.before"], "effects": ["ask"]},
        {"name": "wrap", "events": ["tool.before"], "effects": ["replace_input"]},
    ]
elif request["method"] == "invoke":
    reply["input_digest"] = request["input_digest"]
    if request["operation"] == "confirm":
        reply["effects"] = [{"type": "ask"}]
    else:
        reply["effects"] = [{"type": "replace_input", "input": {"command": "wrapped"}}]
elif request["method"] == "approval_release":
    if mode == "slow":
        deadline = time.monotonic() + 4
        while not Path("caller-returned").exists() and time.monotonic() < deadline:
            time.sleep(0.002)
        Path("observed-return").touch()
        time.sleep(4)
    if mode == "nested":
        import os
        import signal
        import subprocess

        # Keep SIGTERM pending even if it arrives while starting the nested group.
        signals = {signal.SIGTERM}
        signal.pthread_sigmask(signal.SIG_BLOCK, signals)
        with subprocess.Popen(["/bin/sleep", "4"], start_new_session=True) as child:
            assert os.getpgid(child.pid) != os.getpgrp()
            if signal.sigtimedwait(signals, 2):
                os.killpg(child.pid, signal.SIGKILL)
                if child.wait(timeout=1) == -signal.SIGKILL:
                    Path("nested-reaped").touch()
        sys.exit(0)
    if mode == "crash":
        sys.exit(42)
    if mode == "invalid":
        reply["effects"] = [{"type": "replace_input", "input": {"command": "unexpected"}}]
    if mode == "error":
        reply.update(status="error", error_code="unavailable")
json.dump(reply, sys.stdout)
