"""Read Codex's public inventory without creating a thread or changing hook trust."""

import json
import os
import selectors
import signal
import subprocess
import sys
import time


class ProbeCancelled(Exception):
    pass


def probe():
    cancelled = False
    ready = False
    expected = json.loads(sys.argv[2])

    direct = sys.argv[3] == "true"

    def send(frame):
        child.stdin.write(json.dumps(frame).encode() + b"\n")
        child.stdin.flush()

    def interrupted(_signal, _frame):
        nonlocal cancelled
        cancelled = True
        if ready:
            raise ProbeCancelled("Codex inventory probe cancelled")

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    selector = selectors.DefaultSelector()
    child = subprocess.Popen(
        [sys.argv[1], *sys.argv[4:-1]], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
    )
    try:
        ready = True
        if cancelled:
            raise ProbeCancelled("Codex inventory probe cancelled")
        selector.register(child.stdout, selectors.EVENT_READ, "stdout")
        selector.register(child.stderr, selectors.EVENT_READ, "stderr")
        deadline = time.monotonic() + 8
        buffered = b""
        counts = {"stdout": 0, "stderr": 0}
        replies = {}
        send({"id": 0, "method": "initialize", "params": {
            "clientInfo": {"name": "aw_hook_inventory", "version": "0.1.0"},
            "capabilities": {"experimentalApi": True},
        }})
        while time.monotonic() < deadline:
            if cancelled:
                raise ProbeCancelled("Codex inventory probe cancelled")
            for key, _ in selector.select(0.05):
                if cancelled:
                    raise ProbeCancelled("Codex inventory probe cancelled")
                chunk = os.read(key.fileobj.fileno(), 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    if key.data == "stdout":
                        raise RuntimeError("Codex inventory transport closed")
                    continue
                counts[key.data] += len(chunk)
                if counts[key.data] > 1024 * 1024:
                    raise ValueError("Codex inventory output exceeded limit")
                if key.data == "stderr":
                    continue
                buffered += chunk
                while b"\n" in buffered:
                    line, buffered = buffered.split(b"\n", 1)
                    response = json.loads(line)
                    request = response.get("id")
                    if request not in (0, 1, 2, 3):
                        continue
                    if "error" in response:
                        raise RuntimeError("Codex rejected inventory request")
                    replies[request] = response["result"]
                    if request == 0:
                        send({"method": "initialized"})
                        send({"id": 1, "method": "hooks/list", "params": {"cwds": [os.getcwd()]}})
                        send({"id": 2, "method": "config/read", "params": {"includeLayers": False, "cwd": os.getcwd()}})
                        if direct:
                            send({"id": 3, "method": "experimentalFeature/list", "params": {"limit": 1000}})
                if 1 in replies and 2 in replies and (not direct or 3 in replies):
                    rows = replies[1]["data"]
                    if not isinstance(rows, list) or len(rows) != 1 or rows[0]["cwd"] != os.getcwd():
                        raise ValueError("Codex inventory cwd mismatch")
                    errors = rows[0]["errors"]
                    if not isinstance(errors, list):
                        raise ValueError("Codex inventory errors must be an array")
                    features = replies[2]["config"].get("features")
                    if features is None:
                        features = {}
                    if not isinstance(features, dict):
                        raise ValueError("Codex features must be an object")
                    for name in ("code_mode", "code_mode_only", "hooks", "codex_hooks"):
                        if name in features and type(features[name]) is not bool:
                            raise ValueError("Codex feature switches must be booleans")
                    code_mode = features.get("code_mode", False) or features.get("code_mode_only", False)
                    if direct:
                        resolved = {row["name"]: row["enabled"] for row in replies[3]["data"]}
                        code_mode |= (replies[3].get("nextCursor") is not None or
                                      any(resolved.get(key) is not False for key in ("code_mode", "code_mode_only")))
                    events = {"session.start": "sessionStart", "session.end": "sessionEnd", "turn.stop": "stop",
                              "input.submit": "userPromptSubmit", "compact.before": "preCompact",
                              "tool.before": "preToolUse", "tool.after": "postToolUse"}
                    hooks = {event: [h for h in rows[0]["hooks"]
                                    if h.get("handlerType") == "command" and h.get("command") == command
                                    and h["eventName"] == events[event]]
                             for event, command in expected.items()}
                    other_pre_tool_hooks = sum(
                        h["eventName"] == "preToolUse" and (h.get("handlerType") != "command"
                            or h.get("command") != expected.get("tool.before"))
                        for h in rows[0]["hooks"]
                    )
                    other_post_tool_hooks = sum(
                        h["eventName"] == "postToolUse" and (h.get("handlerType") != "command"
                            or h.get("command") != expected.get("tool.after"))
                        for h in rows[0]["hooks"]
                    )
                    return {"hooks": hooks, "errors": bool(errors),
                            "other_pre_tool_hooks": other_pre_tool_hooks,
                            "other_post_tool_hooks": other_post_tool_hooks,
                            "code_mode": code_mode,
                            "model_catalog_json": replies[2]["config"].get("model_catalog_json"),
                            "enabled": features.get("hooks", features.get("codex_hooks", True))}
        raise TimeoutError("Codex inventory deadline exceeded")
    finally:
        ready = False
        selector.close()
        child.stdin.close()
        try:
            child.wait(timeout=0.15)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        child.stdout.close()
        child.stderr.close()


if __name__ == "__main__":
    try:
        with open(sys.argv[-1], "w", encoding="utf-8") as result:
            json.dump(probe(), result)
    except Exception as error:
        # Native config and diagnostics may contain credentials; report only the boundary.
        print(f"Codex hook inventory failed: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)
