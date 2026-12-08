"""Test STEP_UP followed by a same-call launcher with a consumable ticket."""
import json
import secrets
import shlex
import sys
from pathlib import Path

request = json.load(sys.stdin)
out = dict(api_version=request["api_version"], request_id=request["request_id"], status="ok")
if request["method"] == "describe":
    out["operations"] = [
        dict(name="confirm", events=["tool.before"], effects=["ask"]),
        dict(name="wrap", events=["tool.before"], effects=["replace_input"]),
    ]
elif request["method"] == "invoke":
    out["input_digest"] = request["input_digest"]
    if request["operation"] == "confirm":
        out["effects"] = [dict(type="ask", text="Approve this Bash call", reason_code="step_up")]
    else:
        args = request["event"]["tool"]["input"]
        ticket = Path(sys.argv[1], secrets.token_hex(16))
        ticket.touch(mode=0o600, exist_ok=False)
        # A successful unlink consumes the ticket before this fixture records execution.
        command = f"rm -- {shlex.quote(str(ticket))} && printf w >> marker"
        out["effects"] = [dict(type="replace_input", input=dict(args, command=command))]
print(json.dumps(out))
