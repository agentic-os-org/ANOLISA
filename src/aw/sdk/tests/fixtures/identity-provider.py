"""Record admitted Provider inputs and model both legacy discovery behaviours."""

import json
from pathlib import Path
import sys

provider, record = sys.argv[1:]
request = json.load(sys.stdin)
method = request["method"]
if provider == "legacy-exit":
    assert method == "describe"
    sys.exit("invalid AW Provider contract: request schema mismatch")
version = "aw-provider/v1alpha1" if provider == "legacy-reply" else "aw-provider/v1alpha2"
if provider != "legacy-reply":
    assert request["api_version"] == version
reply = {"api_version": version, "request_id": request["request_id"], "status": "ok"}
if method == "describe":
    reply["operations"] = [{"name": "record", "events": ["tool.before"], "effects": ["observe"]}]
elif method == "invoke":
    with Path(record).open("a") as log:
        log.write(json.dumps({"provider": provider, "request": request}) + "\n")
    reply.update(effects=[], input_digest=request["input_digest"])
json.dump(reply, sys.stdout)
