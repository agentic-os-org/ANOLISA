"""Exercise the pinned public reply stream and verify close before reuse."""

import asyncio

from agentscope import event


async def exercise_reply(key, agent, bridge, message, requests, started, teardown):
    stop = {
        "stream-close": event.ReplyStartEvent,
        "tool-resume": event.RequireUserConfirmEvent,
        "active-close": event.ToolResultStartEvent,
        "result-close": event.ToolResultStartEvent,
    }.get(key)
    if stop is None:
        await agent.reply(message)
        return

    stream = agent.reply_stream(message)
    async for item in stream:
        if isinstance(item, stop):
            break
    else:
        raise AssertionError(stop)
    if key in ("active-close", "result-close"):
        await asyncio.wait_for(started.wait(), 4)
        assert len(requests) == 1
    task = bridge.task
    before = len(requests)
    await stream.aclose()
    if key in ("stream-close", "tool-resume"):
        assert task is None, key
    else:
        assert task.closed, key
    assert bridge.reply_task is None and bridge.admission is None
    assert len(requests) == before, (key, requests)
    if key == "active-close":
        assert teardown == [True]
    if key != "tool-resume":
        await agent.reply(message)
        assert len(requests) == 2, (key, requests)
