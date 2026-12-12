"""Forward one Kimi Code CLI PreToolUse notification to an AW observer."""

import asyncio
import json
import sys

from aw_sdk import AwError, Instance
from aw_sdk.sources import confirm_source_routes, source_capabilities

MAX_INPUT_BYTES = 1024 * 1024


def read_invocation() -> dict:
    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("oversized callback")
    event = json.loads(raw)
    if (
        not isinstance(event, dict)
        or event.get("hook_event_name") != "PreToolUse"
        or event.get("client_type") != "kimi_code_cli"
        or not isinstance(event.get("tool_input"), dict)
    ):
        raise ValueError("unexpected callback")
    for key in ("session_id", "tool_call_id", "tool_name"):
        if not isinstance(event.get(key), str) or not event[key].strip():
            raise ValueError("missing native identity")
    return {
        "session_id": event["session_id"],
        "call_id": event["tool_call_id"],
        "name": event["tool_name"],
        "input": event["tool_input"],
    }


async def observe(endpoint: str, invocation: dict) -> None:
    # Command failures in Kimi are fail-open. Never advertise a blocking gate.
    caps = source_capabilities(["tool.before"])
    caps["events"]["tool.before"] = ["observe"]
    instance = Instance(
        endpoint=endpoint,
        target="app",
        availability="required",
        capabilities=caps,
        install=lambda routes: confirm_source_routes(caps, routes),
        environment={},
    )
    try:
        await instance.connect()
        async with await instance.task() as task:
            await task.emit("tool.before", invocation)
    finally:
        await instance.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: kimi_pre_tool.py /absolute/path/to/aw.sock")
    try:
        asyncio.run(observe(sys.argv[1], read_invocation()))
    except (AwError, OSError, ValueError, RecursionError):
        # Exit 2 would block the native tool. Keep callback data out of diagnostics.
        sys.exit("AW could not observe the Kimi tool request")
