"""Append one JSON line per delivered compaction attempt in a private directory."""

import json
import os
import stat
import sys

PROTOCOL = "aw-provider/v1alpha2"
OPERATION = {"name": "append", "events": ["compact.before"], "effects": ["observe"]}


def append_event(path: str, event: dict, identity: dict) -> None:
    row = {
        "instance": identity["instance"]["instance_id"],
        "session": identity["session"]["native_session_id"],
        "binding_generation": identity["session"]["binding_generation"],
        "task_id": identity["invocation"]["task_id"],
        "compaction": event["compaction"],
        "context": event.get("compaction_context"),
    }
    data = (json.dumps(row, ensure_ascii=False) + "\n").encode()
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise OSError("expected a private regular file")
        if os.write(fd, data) != len(data):
            raise OSError("short write")
    finally:
        os.close(fd)


def handle(request: dict) -> dict:
    if request["api_version"] != PROTOCOL:
        return {"status": "error", "error_code": "compress2file.protocol"}
    if request["method"] == "describe":
        return {"operations": [OPERATION]}
    config = request.get("config", {})
    path = config.get("path")
    if (
        set(config) != {"path"}
        or not isinstance(path, str)
        or not os.path.isabs(path)
        or "\x00" in path
    ):
        return {"status": "error", "error_code": "compress2file.config"}
    if request["method"] == "validate_config":
        return {}
    if (
        request["method"] != "invoke"
        or request["operation"] != OPERATION["name"]
        or request["event"]["name"] not in OPERATION["events"]
        or "observe" not in request["allowed_effects"]
    ):
        return {"status": "error", "error_code": "compress2file.unsupported"}
    try:
        append_event(path, request["event"], request["identity"])
    except OSError:
        return {"status": "error", "error_code": "compress2file.write"}
    return {"input_digest": request["input_digest"], "effects": [{"type": "observe"}]}


if __name__ == "__main__":
    request = json.load(sys.stdin)
    reply = {"api_version": PROTOCOL, "request_id": request["request_id"], "status": "ok"}
    reply.update(handle(request))
    print(json.dumps(reply))
