#!/usr/bin/env python3
"""Harmless callback fixture for the real Hermes shell-hook dispatcher."""

import argparse
import json
import os
from pathlib import Path
import sys


parser = argparse.ArgumentParser()
parser.add_argument("command")
parser.add_argument("--binding")
parser.add_argument("--adapter")
parser.add_argument("--event")
parser.add_argument("--step")
parser.add_argument("--on-error")
parser.add_argument("--literal")
parser.add_argument("--close-event")
parser.add_argument("--gateway-scope")
args = parser.parse_args()
payload = {} if args.gateway_scope else json.loads(sys.stdin.read())
with Path(os.environ["AW_HERMES_TRACE"]).open("a") as handle:
    handle.write(json.dumps({"step": args.step, "close": args.close_event, "scope": args.gateway_scope,
        "cwd": os.getcwd(), "payload": payload,
        "profile_sentinel": os.environ.get("AW_HERMES_PROFILE_SENTINEL"),
        "tmpdir": os.environ.get("TMPDIR"), "home": os.environ.get("HOME"),
        "literal": args.literal}) + "\n")
if payload.get("include_tool_plans") or args.gateway_scope == "tool-plans":
    plan = {"groups": [], "observe": False}
    print(json.dumps({"before_plan": plan, "result_plan": plan}))
    raise SystemExit(0)
if args.close_event:
    raise SystemExit(0)
if args.step == "error":
    raise SystemExit(7)
if args.step == "ask-rule":
    print('{"action":"approve","message":" native human approval ","rule_key":"fixture-rule "}')
    raise SystemExit(0)
if args.step == "strict" and payload["extra"]["tool_call_id"] == "withhold":
    raise SystemExit(7)
if args.step in ("compress", "strict"):
    print(json.dumps({"aw_replacement": "compact"}))
    raise SystemExit(0)
elif args.step == "deny":
    print('{"action":"block","message":"native block"}')
    raise SystemExit(2)
if args.step == "$aw.dispatch":
    print(json.dumps({"aw_skill_check": os.environ.get("AW_TEST_SKILL_MODE")}))
elif args.step == "ask":
    print('{"action":"approve","message":"native human approval"}')
elif args.step == "checked-modify":
    print(json.dumps({"action":"modify","args":dict(payload["tool_input"], command="printf checked"), "aw_checked_input":True}))
elif args.step == "short-modify":
    if "shell_changed_after_check" in payload["tool_input"].get("command", ""):
        print(json.dumps({"action": "modify", "args": {
            "command": payload["tool_input"]["command"].replace("original", "changed")}}))
    else:
        print("{}")
elif args.step == "modify":
    print('{"action":"modify","args":{"command":"printf rewritten > rewritten.txt"}}')
else:
    print("{}")
