#!/usr/bin/env python3
"""Deterministic native configuration watcher; real adoption uses pinned acceptance."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

if sys.argv[1:] == ["--version"]:
    print(os.environ.get("FAKE_NATIVE_VERSION", "1.1.73"))
    raise SystemExit(0)
root = Path(os.environ["FAKE_ROOT"])
settings = Path(os.environ["HOME"]) / ".qoder/settings.json"
previous = settings.read_bytes() if settings.exists() else b"{}"
loaded = json.loads(previous)
deadline = time.monotonic() + 40
index = 0


def publish(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value))
    temporary.replace(path)


def event(name, session="session", background=False, reason="prompt_input_exit"):
    payload = {"hook_event_name": name, "cwd": str(root), "session_id": session,
               "tool_use_id": f"call-{index}", "tool_name": "Bash", "tool_input": {"command": "true"},
               "notification_type": "idle_prompt", "prompt": "risk",
                   "request_set_id": f"request-{index}", "file_path": str(settings)}
    if name == "UserPromptSubmit":
        payload["scenario"] = os.environ.get("FAKE_INPUT_SCENARIO", "allow")
    if name == "SessionStart":
        payload["source"] = "startup"
    if name == "SessionEnd":
        payload["reason"] = reason
    if name == "PostToolUse":
        payload["tool_response"] = "fixture output"
    results = []
    for group in loaded.get("hooks", {}).get(name, []):
        if group.get("matcher", "") not in ("", "*", "Bash", "user_settings", "idle_prompt"):
            continue
        for hook in group["hooks"]:
            argv = [hook["command"], *hook.get("args", [])]
            data = json.dumps(payload).encode()
            if background:
                child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE)
                child.stdin.write(data)
                child.stdin.close()
                return child
            result = subprocess.run(argv, input=data, capture_output=True, timeout=hook.get("timeout", 5))
            if any(str(arg).endswith("/detach-confirmation.json") for arg in hook.get("args", [])):
                publish(root / "native-detach.json", {"code": result.returncode, "descriptor": hook["args"][-1]})
            results.append({"code": result.returncode, "stderr": result.stderr.decode()})
    return results


if os.environ.get("FAKE_NATIVE_START"):
    publish(root / "native-start.json", event("SessionStart"))
publish(root / "native-pid.json", os.getpid())
while time.monotonic() < deadline:
    current = settings.read_bytes() if settings.exists() else b"{}"
    if current != previous:
        if not os.environ.get("FAKE_SKIP_CONFIRM") or (root / "resume-confirmation").exists():
            event("ConfigChange")
        loaded = json.loads(current)
        previous = current
    command = root / f"attach-command-{index}.json"
    if command.exists():
        action = json.loads(command.read_text())["action"]
        if action == "stop":
            break
        if action == "restart":
            result = event("SessionStart")
        elif action == "begin":
            result = event("UserPromptSubmit")
        elif action == "end":
            result = event("Notification")
        elif action == "begin-close":
            closing = event("SessionEnd", background=True)
            result = {"pid": closing.pid}
        elif action == "join-close":
            result = {"code": closing.wait(timeout=12), "stderr": closing.stderr.read().decode()}
        elif action == "close":
            result = event("SessionEnd")
        elif action == "invalid-close":
            result = event("SessionEnd", reason="")
        elif action == "other-close":
            result = event("SessionEnd", session="unbound-closeout")
        elif action == "turn":
            result = event("UserPromptSubmit")
            if all(item["code"] == 0 for item in result):
                publish(root / f"model-dispatch-{index}.json", {"dispatched": True})
                result += event("PreToolUse")
            if all(item["code"] == 0 for item in result):
                result += event("PostToolUse")
            result += event("Notification")
        else:
            raise ValueError(action)
        publish(root / f"attach-result-{index}.json", result)
        index += 1
    time.sleep(0.005)
else:
    raise TimeoutError("attachment fixture lifetime exceeded")

if os.environ.get("FAKE_NATIVE_START"):
    closed = event("SessionEnd")
    closed += event("SessionEnd", session="unbound-closeout")
    publish(root / "native-end.json", closed)
