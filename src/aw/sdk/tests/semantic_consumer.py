"""Adopt semantic decisions using only the installed public Python package."""

import asyncio
import os
import sys
from urllib.request import urlopen
from aw_sdk import AwError, Instance
from aw_sdk.sources import LanguageSource

# Registration and Scope opening can each discover two Providers with 2 s deadlines.
RPC_TIMEOUT_MS = 5000


async def main() -> None:
    capabilities = {
        "adapter": "sdk",
        "version": "aw-hook-source/v1",
        "entrypoint": "application",
        "events": {
            "model.before_request": ["observe", "block"],
            "compact.before": ["observe"],
            "session.start": ["observe"],
            "turn.stop": ["observe", "block"],
            "session.end": ["observe"],
            "input.submit": ["observe", "block"],
            "tool.before": ["observe", "block"],
            "tool.after": ["observe"],
        },
    }
    instance = Instance(
        endpoint=sys.argv[1],
        target="app",
        timeout_ms=RPC_TIMEOUT_MS,
        availability="required",
        capabilities=capabilities,
        install=lambda routes: all(
            h["event"] in capabilities["events"] and not h.get("replace_result")
            for h in routes["hooks"]
        ),
    )
    try:
        assert await instance.connect()
        if os.environ.get("AW_SEMANTIC_EMPTY") == "1":
            async with await instance.task() as task:
                payload = {"session_id": "session", "call_id": "empty", "name": "bash", "input": {}}
                for event in ("tool.before", "tool.after"):
                    assert await task.emit(
                        event, {**payload, **({"result": "done"} if event == "tool.after" else {})}
                    ) == {"decision": "continue", "coverage": "checked"}
            return
        source = LanguageSource(instance)
        async with source.session("restored") as session:
            for epoch in ("first-open", "resumed"):
                await session.session_start(session_epoch=epoch)
                await session.compact_before(
                    "manual", operation_id=epoch,
                    context={"scope": "history", "messages": [{"text": "private-" + epoch}]},
                )
                await session.session_end("owner_closed", session_epoch=epoch)
                try:
                    await session.session_end("owner_closed", session_epoch=epoch)
                except AwError as error:
                    assert error.code in {"native_event_closed", "step_unknown_or_claimed"}, error
                else:
                    raise AssertionError("expected a terminal receipt for the repeated close")
        async with source.session("model") as session:
            for attempt, model in enumerate(("allowed", "fault", "denied", "allowed"), 1):
                body = ('{"model": "' + model + '", "input": "测试"}').encode()
                result = await session.before_model_request(
                    request_id="logical", attempt=attempt, api="responses", model=model, body=body
                )
                assert result["coverage"] == "checked"
                if result["decision"] == "continue":
                    with urlopen(sys.argv[2], data=body, timeout=3) as response:
                        assert response.status == 204
                else:
                    assert result["decision"] == "block"
        await source.close()
        async with await instance.task() as task:
            assert await task.emit("session.start", {"session_id": "session"}) == {
                "decision": "continue", "coverage": "checked",
            }
            assert await task.emit(
                "input.submit", {"session_id": "session", "turn_id": "turn", "text": "deny"}
            ) == {"decision": "block", "coverage": "checked"}
            executions = 0
            for command in ("deny", "allow"):
                payload = {
                    "session_id": "session",
                    "call_id": command,
                    "name": "bash",
                    "input": {"command": command},
                }
                reply = await task.emit("tool.before", payload)
                assert reply["coverage"] == "checked"
                if reply["decision"] == "continue":
                    executions += 1
                    assert await task.emit("tool.after", {**payload, "result": "done"}) == {
                        "decision": "continue",
                        "coverage": "checked",
                    }
            assert executions == 1
            for event, payload, code in [
                (
                    "tool.before",
                    {
                        "session_id": "session",
                        "call_id": "bad",
                        "name": "bash",
                        "input": {},
                        "instance_id": "foreign",
                    },
                    "sdk_input_invalid",
                ),
                ("agent.end", {}, "semantic_event_unavailable"),
            ]:
                try:
                    await task.emit(event, payload)
                except AwError as error:
                    assert error.code == code
                else:
                    raise AssertionError("invalid callback accepted")
            assert await task.emit(
                "turn.stop", {"session_id": "session", "turn_id": "turn", "reason": "timeout"}
            ) == {"decision": "block", "coverage": "checked"}
            assert await task.emit("session.end", {"session_id": "session", "reason": "cancelled"}) == {
                "decision": "continue", "coverage": "checked",
            }
    finally:
        await instance.close()
    capabilities["events"]["tool.after"].append("block")
    inflated = Instance(
        endpoint=sys.argv[1],
        target="app",
        timeout_ms=RPC_TIMEOUT_MS,
        availability="required",
        capabilities=capabilities,
        install=lambda _: True,
    )
    try:
        try:
            await inflated.connect()
        except AwError as error:
            assert error.code == "binding_preflight", error
        else:
            raise AssertionError("unsupported effect accepted")
    finally:
        await inflated.close()


asyncio.run(main())
