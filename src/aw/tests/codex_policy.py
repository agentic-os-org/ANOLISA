"""Public Provider fixture records original results, denials and fresh-call retry."""

import json
from pathlib import Path
import sys

request = json.load(sys.stdin)
mode, path = sys.argv[1:]
reply = {"api_version": request["api_version"], "request_id": request["request_id"], "status": "ok"}
if request["method"] == "describe":
    reply["operations"] = [
        {"name": "lifecycle", "events": ["session.start", "turn.stop", "session.end"], "effects": ["observe"]},
        {"name": "scan_prompt", "events": ["input.submit"], "effects": ["observe", "block"]},
        {"name": "scan", "events": ["tool.before"], "effects": ["observe", "block"]},
        {"name": "retry", "events": ["tool.before"], "effects": ["observe", "block"]},
        {"name": "record", "events": ["tool.after"], "effects": ["observe", "replace_result"]},
    ]
    if mode == "compact":
        reply["operations"] = [
            {"name": op, "events": ["compact.before"], "effects": ["observe"]}
            for op in ("fail", "observe")
        ]
    if mode == "approval":
        reply["operations"].append({"name": "approval", "events": ["tool.before"], "effects": ["ask", "observe"]})
elif request["method"] == "invoke":
    with Path(path).open("a") as stream:
        stream.write(json.dumps(request) + "\n")
    op = request["operation"]
    if mode == "compact" and op == "fail":
        sys.exit(1)
    command = request["event"]["tool"]["input"].get("command", "") if op in ("scan", "retry", "record") else ""
    if mode == "offline" or (mode in ("after-failure", "replace-failure", "replace-report-failure") and op == "record"):
        sys.exit(1)
    reply["input_digest"] = request["input_digest"]
    reply["effects"] = [{"type": "observe", "reason_code": "observed"}]
    if op == "approval" and any(tag in request["event"]["tool"]["raw_input_json"]
                                for tag in ("policy-", "native-deny")):
        reply["effects"] = [{"type": "ask", "reason_code": "fixture_confirmation"}]
    if op == "scan_prompt" and (mode == "prompt-deny" or
                                "BLOCK_ME" in request["event"]["input"]["text"]):
        reply["effects"] = [{"type": "block", "reason_code": "prompt_denied"}]
    if op == "scan" and (mode == "deny" or "CANDIDATE" in command):
        reply["effects"] = [{"type": "block", "reason_code": "security_denied"}]
    if op == "retry" and mode == "retry" and "ORIGINAL" in command:
        reply["effects"] = [{"type": "block", "reason_code": "tokenless_retry",
                             "text": "Retry with printf CANDIDATE > AW_MUST_NOT_EXIST"}]
    if op == "record" and (mode in ("replace", "replace-apply", "replace-mcp", "replace-mcp-default", "replace-parallel")
                           or (mode == "replace-long" and "AW_LONG_DONE" in
                               request["event"]["tool"].get("result_projection", {}).get("text", ""))):
        text = "AW_REDACTED_RESULT"
        if mode == "replace-parallel":
            text = "AW_REDACTED_" + request["event"]["tool"]["call_id"][-1].upper()
        reply["effects"] = [{"type": "replace_result", "text": text}]
    if op == "record" and mode == "observe-gateway" and "AW_SCAN_UNAVAILABLE" in str(request["event"]["tool"]["result"]):
        sys.exit(1)
    # Observe media without a text projection so the gateway can apply its image policy.
    if op == "record" and mode == "replace-gateway" and "result_projection" in request["event"]["tool"]:
        text = request["event"]["tool"]["result_projection"]["text"]
        if "AW_SCAN_UNAVAILABLE" in text:
            sys.exit(1)
        reply["effects"] = [{"type": "replace_result",
                             "text": text.replace("sample-pii", "[pii]").replace("AW_MCP_ORIGINAL", "[pii]")}]
print(json.dumps(reply))
