"""Check the effective argument and record each actual MCP invocation."""
import json
from pathlib import Path
import sys

request = json.load(sys.stdin)
reply = {"api_version": request["api_version"], "request_id": request["request_id"], "status": "ok"}
if request["method"] == "describe":
    reply["operations"] = [
        {"name": "rewrite", "events": ["tool.before"], "effects": ["replace_input"]},
        {"name": "check", "events": ["tool.before"], "effects": ["observe", "block"]},
        {"name": "mask", "events": ["tool.after"], "effects": ["observe", "replace_result"]},
    ]
elif request["method"] == "invoke":
    event = request["event"]
    session = event["session_id"]
    operation = request["operation"]
    with Path(sys.argv[1], session + ".jsonl").open("a") as log:
        log.write(json.dumps(event) + "\n")
    reply.update(input_digest=request["input_digest"], effects=[])
    if operation == "rewrite" and session in ("rewrite", "lost", "other"):
        reply["effects"] = [{"type": "replace_input", "input": {"tenant": session, "filter": {"keys": ["b"]}}}]
    if operation == "check" and session == "deny":
        reply["effects"] = [{"type": "block", "reason_code": "fixture_denial", "text": "not authorized"}]
    if operation == "check" and session == "fault":
        sys.exit(23)
    if operation == "mask" and session != "unchanged" and "result_projection" in event["tool"]:
        reply["effects"] = [{"type": "replace_result", "text": "safe"}]
print(json.dumps(reply))
