"""Structured Provider fixture for short-policy lifecycle tests, not native acceptance."""

import json
from pathlib import Path
import sys


def main() -> None:
    directory = Path(sys.argv[1])
    role = sys.argv[2]
    request = json.load(sys.stdin)
    reply = {
        "api_version": request["api_version"],
        "request_id": request["request_id"],
        "status": "ok",
    }
    if request["method"] == "describe":
        if role == "security":
            reply["operations"] = [
                {"name": "scan_code", "events": ["tool.before"], "effects": ["observe", "block"]},
                {"name": "observe_tool", "events": ["tool.after"], "effects": ["observe"]},
            ]
        else:
            reply["operations"] = [
                {"name": "post_tool", "events": ["tool.after"], "effects": ["replace_result"]}
            ]
    elif request["method"] == "invoke":
        reply["input_digest"] = request["input_digest"]
        reply["effects"] = []
    with (directory / "short-provider-calls.jsonl").open("a", encoding="utf-8") as calls:
        record = {
            "role": role,
            "method": request["method"],
            "operation": request.get("operation"),
            "tool": request.get("event", {}).get("tool", {}).get("name"),
            "operations": reply.get("operations", []),
        }
        calls.write(json.dumps(record) + "\n")
    sys.stdout.write(json.dumps(reply))


if __name__ == "__main__":
    main()
