"""Call evidence for application-owned adapters using native AgentScope replies."""

import asyncio
import json
from decimal import Decimal
from pathlib import Path

from aw_sdk._source_helpers import is_plain_json
from aw_sdk.deployment import object_fields
from aw_sdk.transport import AwError


def tool_directory(value: str | Path | None, error: Exception) -> str | None:
    """Resolve a local tool directory, or keep an explicitly independent call."""
    if value is None:
        return None
    path = Path(value)
    if not path.is_absolute() or not path.is_dir():
        raise error
    return str(path.resolve(strict=True))


def tool_arguments(raw):
    """Verify the Toolkit's Python projection before sending it over the wire."""
    parsed = json.loads(raw, object_pairs_hook=object_fields)
    if (
        not isinstance(parsed, dict)
        or not is_plain_json(parsed, wire_integers=True)
        or json.loads(raw, parse_float=Decimal) != parsed
    ):
        raise ValueError("unsupported tool arguments")
    return parsed


def model_calls(blocks):
    calls = {}
    for block in blocks:
        if block.id in calls:
            raise AwError("duplicate_model_call")
        calls[block.id] = (block.name, block.input)
    return calls


_closing_drivers = set()


async def require_open_reply(driver):
    """A native tool may consume cancellation while its reply is draining."""
    if driver in _closing_drivers:
        # Deliver any pending Task.cancel() here. Otherwise a second cancellation
        # could interrupt Scope release after the native loop handles this one.
        await asyncio.sleep(0)
        raise asyncio.CancelledError


async def owned_reply_stream(stream, agent):
    """Keep the native reply in one task through its cancellation and finalizers."""
    demand = asyncio.Event()
    output = asyncio.Queue(maxsize=1)
    advancing = interrupt = False

    async def drive():
        nonlocal advancing, interrupt
        owner = asyncio.current_task()
        try:
            while True:
                if owner not in _closing_drivers:
                    await demand.wait()
                    demand.clear()
                if interrupt:
                    owner.cancel()
                    interrupt = False
                advancing = True
                try:
                    item = await anext(stream)
                finally:
                    advancing = False
                if owner not in _closing_drivers:
                    output.put_nowait((item, None))
        except BaseException as error:
            if owner not in _closing_drivers:
                output.put_nowait((None, error))
            elif not isinstance(error, (asyncio.CancelledError, StopAsyncIteration)):
                raise
        finally:
            await stream.aclose()

    driver = asyncio.create_task(drive())
    try:
        while True:
            demand.set()
            item, error = await output.get()
            if isinstance(error, StopAsyncIteration):
                return
            if error is not None:
                raise error
            yield item
    finally:
        if not driver.done():
            _closing_drivers.add(driver)
            driver.add_done_callback(_closing_drivers.discard)
            if advancing:
                driver.cancel()
            elif not agent.state.has_awaiting_tool_calls(agent.name) or any(
                call.state == "allowed"
                for call in agent.state.get_unfinished_tool_calls(agent.name)
            ):
                # Deliver cancellation inside the next native pull, where
                # AgentScope owns and joins any concurrent tool workers.
                interrupt = True
            demand.set()
        deadline = asyncio.get_running_loop().time() + 6
        interrupted = None
        while not driver.done():
            try:
                _, pending = await asyncio.wait(
                    {driver}, timeout=deadline - asyncio.get_running_loop().time()
                )
            except asyncio.CancelledError as error:
                # Only native cancellation may unwind the tool. A caller
                # cancelling aclose must still wait for the same cleanup.
                interrupted = error
                continue
            if pending:
                raise AwError("agentscope_stream_cleanup_timeout")
        if not driver.cancelled():
            driver.result()
        if interrupted is not None:
            raise interrupted


def park_calls(agent, calls):
    state = agent.state
    if state.has_awaiting_tool_calls(agent.name):
        # Pending siblings may be dispatched only after an earlier confirmation.
        pending = {
            c.id: calls[c.id] for c in state.get_unfinished_tool_calls(agent.name) if c.id in calls
        }
        return state.session_id, state.reply_id, pending
    return None


def resume_calls(agent, inputs, parked):
    if parked is None:
        return {}
    session, reply, calls = parked
    state = agent.state
    if (
        state.session_id != session
        or state.reply_id != reply
        or not state.has_awaiting_tool_calls(agent.name)
    ):
        return {}
    # Native validation rejects ordinary messages while waiting. Keep the
    # evidence for that reply even when validation exits with an error.
    if getattr(inputs, "reply_id", reply) != reply:
        raise ValueError("confirmation belongs to a different reply")
    return calls
