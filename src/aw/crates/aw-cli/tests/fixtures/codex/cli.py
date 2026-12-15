#!/usr/bin/env python3
"""Deterministic CLI/inventory fixture; real Codex adoption is a separate suite."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time

root = Path(os.environ["FAKE_ROOT"])
home = Path(os.environ["CODEX_HOME"])


def publish(name, text):
    temporary = root / f"{name}.tmp"
    temporary.write_text(text)
    temporary.replace(root / name)


def write_pid(name):
    pid = os.getpid()
    started = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    publish(name, f"{pid} {started}")


if sys.argv[1:] == ["--version"]:
    print("codex-cli " + os.environ.get("FAKE_CODEX_VERSION", "0.163.0"))
    sys.exit(0)
hooks = json.loads((home / "hooks.json").read_text())["hooks"]
if sys.argv[1:2] == ["app-server"] and "AW_CODEX_CONFIG" not in os.environ:
    (root / "codex-probe-remote-control").write_text(
        os.environ.get("CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED", ""))
    (root / "codex-probe-args").write_text(json.dumps(sys.argv[1:]))
    if os.environ.get("FAKE_CODEX_PROBE_HOLD") == "1":
        write_pid("codex-probe.pid")
        time.sleep(30)
        sys.exit(1)
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        if "id" not in request:
            continue
        result = {}
        if method == "hooks/list":
            result = {"data": [{"cwd": os.getcwd(), "errors": [], "warnings": [], "hooks": [
                {"eventName": {"SessionStart": "sessionStart", "SessionEnd": "sessionEnd", "Stop": "stop",
                               "UserPromptSubmit": "userPromptSubmit",
                               "PreToolUse": "preToolUse", "PostToolUse": "postToolUse"}[event],
                 "handlerType": hook["type"], "command": hook.get("command"), "enabled": True, "async": False,
                 "matcher": group.get("matcher"), "timeoutSec": hook["timeout"],
                 "trustStatus": os.environ.get("FAKE_CODEX_TRUST", "trusted")}
                for event, groups in hooks.items() for group in groups for hook in group["hooks"]
            ]}]}
        if method == "experimentalFeature/list":
            result = {"data": [{"name": k, "enabled": False} for k in ("code_mode", "code_mode_only")]}
        if method == "config/read":
            result = {"config": {"features": {"hooks": os.environ.get("FAKE_CODEX_DISABLED") != "1"}}}
            catalog = home / "model-catalog.json"
            catalog.write_text(json.dumps({"models": [{"slug": "fixture", "tool_mode": "direct"}]}))
            result["config"]["model_catalog_json"] = str(catalog)
        if method == "hooks/list" and os.environ.get("FAKE_CODEX_INVENTORY"):
            mode = os.environ["FAKE_CODEX_INVENTORY"]
            row = result["data"][0]
            if mode == "missing":
                row["hooks"] = []
            elif mode == "duplicate":
                row["hooks"] *= 2
            elif mode == "hook-disabled":
                row["hooks"][0]["enabled"] = False
            elif mode == "async":
                row["hooks"][0]["async"] = True
            elif mode == "inventory-error":
                row["errors"] = [{"message": "invalid native Hook"}]
        if method == "hooks/list" and "FAKE_CODEX_ERRORS" in os.environ:
            result["data"][0]["errors"] = json.loads(os.environ["FAKE_CODEX_ERRORS"])
        if method == "config/read" and "FAKE_CODEX_FEATURES" in os.environ:
            result["config"]["features"] = json.loads(os.environ["FAKE_CODEX_FEATURES"])
        print(json.dumps({"id": request["id"], "result": result}), flush=True)
    sys.exit(0)

(root / "codex-started").write_text(json.dumps(sys.argv[1:]))
if sys.argv[1] == "app-server":
    (root / "codex-started-remote-control").write_text(
        os.environ.get("CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED", ""))
mode = os.environ.get("FAKE_CODEX_APP_MODE", "allow") if sys.argv[1] == "app-server" else sys.argv[-1]
if mode == "capacity":
    publish("codex-chain", os.environ["AW_CODEX_CONFIG"])
    deadline = time.monotonic() + 10
    while not (root / "capacity-ready").exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("capacity test did not release Codex")
        time.sleep(0.01)
    mode = "allow"
if mode == "hold":
    write_pid("codex.pid")
    time.sleep(30)
    sys.exit(1)
native = {"cwd": os.getcwd(), "session_id": "codex-session", "turn_id": "turn",
          "tool_use_id": "call", "tool_name": "Bash", "tool_input": {"command": mode}, "scenario": mode}
if mode in ("replace-mcp", "replace-mcp-failure", "replace-media"):
    native["tool_name"] = "mcp__fixture__echo"
results = []
for event in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse"):
    if event == "SessionStart" and event not in hooks:
        continue
    native["hook_event_name"] = event
    if event == "UserPromptSubmit":
        native["prompt"] = mode
    if event == "PostToolUse":
        if mode == "replace-media":
            native["tool_response"] = {"content": [{"type": "image", "data": "abc"}], "isError": False}
        elif native["tool_name"] == "mcp__fixture__echo":
            native["tool_response"] = {"content": [{"type": "text", "text": "original output"}], "isError": False}
        elif mode in ("replace", "replace-failure"):
            native["tool_response"] = "original output"
        else:
            native["tool_response"] = {"stdout": "original output", "stderr": "original error", "exit_code": 7}
    payload = ({"hook_event_name": event, "session_id": native["session_id"], "cwd": native["cwd"]}
               if event == "SessionStart" else native)
    blocked = False
    for group in hooks[event]:
        for hook in group["hooks"]:
            result = subprocess.run(hook["command"], shell=True, input=json.dumps(payload),
                                    text=True, capture_output=True, timeout=10)
            results.append({"event": event, "code": result.returncode, "stdout": result.stdout,
                            "stderr": result.stderr})
            blocked |= result.returncode == 2
    if blocked:
        break
    if event == "PreToolUse":
        if os.environ.get("FAKE_CODEX_EXPECT_SHADOW") == "1":
            deadline = time.monotonic() + 1
            while "slow\n" not in (root / "policy-calls").read_text():
                if time.monotonic() >= deadline:
                    raise TimeoutError("slow shadow was not scheduled")
                time.sleep(0.005)
        (root / "codex-tool-executed").write_text("yes")
print(json.dumps({"results": results, "response": native.get("tool_response")}))
