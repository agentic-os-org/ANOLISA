"""Structured AW Provider for the real Hermes Gateway result adoption fixture."""

import json
from pathlib import Path
import sys


request = json.load(sys.stdin)
root = Path(sys.argv[1])
reply = {"api_version": "aw-provider/v1alpha1", "request_id": request["request_id"],
         "status": "ok"}
if request["method"] == "describe":
    reply["operations"] = [
        {"name": "confirm", "events": ["tool.before"], "effects": ["ask"]},
        {"name": "lifecycle", "events": ["session.start", "turn.stop", "session.end"], "effects": ["observe"]},
        {"name": "check", "events": ["tool.before"], "effects": ["observe", "block"]},
        {"name": "record", "events": ["tool.after"], "effects": ["observe", "replace_result"]},
    ]
elif request["method"] == "invoke":
    event = request["event"]
    if event["name"] == "tool.after" and (root / "fault").exists():
        raise SystemExit(1)
    with (root / "provider.jsonl").open("a") as stream:
        stream.write(json.dumps({**event, "fixture_provider_cwd": str(Path.cwd()),
                                "fixture_revision": request["config_revision"]}) + "\n")
    if request["operation"] == "check" and "rounds" in event["tool"]["input"].get("command", ""):
        raise SystemExit(1)
    reply["input_digest"] = request["input_digest"]
    if request["operation"] == "confirm" and event["tool"]["input"]["command"].startswith("printf"):
        reply["effects"] = [{"type": "ask", "text": "Review this terminal call"}]
    elif event["name"] == "tool.before" and "AW_DENY_TEST" in json.dumps(event["tool"]["input"]):
        reply["effects"] = [{"type": "block", "reason_code": "gateway_denial_fixture"}]
    elif event["name"] == "tool.after" and "result_projection" in event["tool"]:
        reply["effects"] = [{"type": "replace_result",
                             "text": request["config"].get("replacement", "MODEL_VISIBLE_REPLACEMENT")}]
    else:
        reply["effects"] = []
print(json.dumps(reply))
