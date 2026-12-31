"""A bounded description barrier exposes policy preparation to race tests."""

import json
from pathlib import Path
import sys
import time

directory = Path(sys.argv[1])
request = json.load(sys.stdin)
reply = {"api_version": "aw-provider/v1alpha2", "request_id": request["request_id"], "status": "ok"}
if request["method"] == "describe":
    if (directory / "hold").exists():
        (directory / "preparing").touch()
        deadline = time.monotonic() + 5
        while not (directory / "release").exists():
            if time.monotonic() >= deadline:
                sys.exit(90)
            time.sleep(0.005)
    reply["operations"] = [
        {"name": "transform", "events": ["tool.after"], "effects": ["replace_result"]},
        {"name": "confirm", "events": ["tool.before"], "effects": ["ask"]},
        {"name": "permission", "events": ["permission.request"], "effects": ["block"]},
        {"name": "wrap", "events": ["tool.before"], "effects": ["replace_input"]},
        {"name": "correlate", "events": ["session.start", "tool.before", "session.end"],
         "effects": ["observe"]},
        {"name": "observe", "events": ["tool.before", "tool.after"], "effects": ["observe"]}]
elif request["method"] == "invoke":
    (directory / "invoked").touch()
    reply.update(input_digest=request["input_digest"], effects=[])
    if request["operation"] == "transform":
        with (directory / "transforms.jsonl").open("a") as requests:
            requests.write(json.dumps(request) + "\n")
        mode = request["config"]["mode"]
        if mode == "fail":
            sys.exit(1)
        if mode == "timeout":
            time.sleep(4)
        if mode == "mask":
            reply["effects"] = [{"type": "replace_result", "text": "[REDACTED]"}]
        if mode == "compact":
            text = request["event"]["tool"]["result_projection"]["text"]
            reply["effects"] = [{"type": "replace_result", "text": "short " + text}]
    elif request["operation"] == "confirm":
        reply["effects"] = [{"type": "ask", "reason_code": "confirm"}]
    elif request["operation"] == "correlate":
        with (directory / "session-requests.jsonl").open("a") as requests:
            requests.write(json.dumps(request) + "\n")
    elif request["operation"] == "permission" and request["event"]["session_id"] == "deny":
        reply["effects"] = [{"type": "block"}]
    elif request["operation"] == "wrap":
        (directory / "wrapped").touch()
        original = request["event"]["tool"]["input"]
        reply["effects"] = [{"type": "replace_input", "input": {**original, "command": "sandbox " + original["command"]}}]
json.dump(reply, sys.stdout)
