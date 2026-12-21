"""Installed Python SDK event drain, cancellation and reserved control capacity."""

import asyncio
import os
from pathlib import Path
import sys

from aw_sdk import AwError, Instance
from aw_sdk.transport import rpc


async def main() -> None:
    endpoint, root, rounds = sys.argv[1:]
    client = Instance(
        endpoint=endpoint,
        target="app",
        availability="required",
        timeout_ms=2000,
        capabilities={
            "adapter": "sdk",
            "version": "aw-hook-source/v1",
            "entrypoint": "application",
            "events": {"tool.before": ["observe", "block"]},
        },
        install=lambda _: True,
    )

    def native(call: str, **input: object) -> dict:
        return {
            "api_version": "aw-hook-source/v1",
            "event": "tool.before",
            "session_id": "session",
            "call_id": call,
            "name": "tool",
            "input": input,
        }

    async def probe(operation: dict) -> dict:
        return (await rpc(endpoint, client.connection["identity"], operation, 2000))["result"]

    try:
        await client.connect()
        task = await client.task()
        first, second = task.routes["hooks"]
        await task.invoke_native(first, native("partial"))
        assert (await probe({"method": "status"}))["resources"]["usage"]["event_slots"] == 1
        await task.close_event(first, native("partial"))
        assert (await probe({"method": "status"}))["resources"]["usage"]["event_slots"] == 0
        try:
            await task.invoke_native(second, native("partial"))
            raise AssertionError("closed event accepted")
        except AwError as error:
            assert error.code == "native_event_closed", error
        await task.emit("tool.before", native("complete"))
        async with asyncio.timeout(2):
            while (await probe({"method": "status"}))["resources"]["usage"]["event_slots"]:
                await asyncio.sleep(0.01)
        for attempt in range(2 * int(rounds)):
            explicit = attempt % 2 == 0
            call = f"{'cancelled' if explicit else 'aborted'}-{attempt // 2}"
            (Path(root) / "event-pid").unlink(missing_ok=True)
            pending = asyncio.create_task(task.invoke_native(first, native(call, slow=True)))
            async with asyncio.timeout(5):
                while not (Path(root) / "event-pid").exists():
                    await asyncio.sleep(0.01)
            pid = int((Path(root) / "event-pid").read_text())
            assert (await probe({"method": "sdk_control", "command": {"action": "list"}}))[
                "applications"
            ] == []
            start = asyncio.get_running_loop().time()
            if explicit:
                await task.close_event(first, native(call, slow=True))
            pending.cancel()
            try:
                await pending
                raise AssertionError("cancellation swallowed")
            except asyncio.CancelledError:
                pass
            except AwError:
                assert explicit
            assert asyncio.get_running_loop().time() - start < 3
            try:
                os.kill(pid, 0)
                raise AssertionError("Provider still running after cancellation")
            except ProcessLookupError:
                pass
            assert (await probe({"method": "status"}))["resources"]["usage"]["event_slots"] == 0
            await task.emit("tool.before", native(f"fresh-{call}"))
        (Path(root) / "event-pid").unlink(missing_ok=True)
        pending = asyncio.create_task(task.invoke_native(first, native("scope-close", slow=True)))
        async with asyncio.timeout(5):
            while not (Path(root) / "event-pid").exists():
                await asyncio.sleep(0.01)
        pid = int((Path(root) / "event-pid").read_text())
        await task.close()
        try:
            await pending
            raise AssertionError("closed Scope completed a pending step")
        except AwError:
            pass
        try:
            os.kill(pid, 0)
            raise AssertionError("Provider survived Scope close")
        except ProcessLookupError:
            pass
        # A later step can fail validation after the first step took the only slot.
        managed = await client.task()
        scope = {"instance_id": managed.binding["instance_id"]}
        await managed.call(dict(scope, method="enable_invocations"))
        invocation = dict(scope, sequence=1, call_id="mismatch")
        await managed.call(
            dict(invocation, method="register_invocation", tool_name="tool", input={})
        )
        await managed.invoke_native(first, native("mismatch"))
        assert (await probe({"method": "status"}))["resources"]["usage"]["event_slots"] == 1
        try:
            await managed.invoke_native(second, native("mismatch", changed=True))
            raise AssertionError("changed input accepted")
        except AwError as error:
            assert error.code == "invocation_input_mismatch", error
        assert (await probe({"method": "status"}))["resources"]["usage"]["event_slots"] == 0
        next_task = await client.task()
        result = await next_task.emit("tool.before", native("next-task"))
        assert result == {"decision": "continue", "coverage": "checked"}
        await managed.call(dict(invocation, method="finish_invocation"))
        # Explicit close must still report a retired invocation.
        try:
            await managed.close_event(second, native("mismatch"))
            raise AssertionError("retired invocation closed")
        except AwError as error:
            assert error.code == "invocation_retired_or_unknown", error
            assert managed.connection_error.code == error.code
        await managed.close()
        await next_task.close()
    finally:
        await client.close()


asyncio.run(main())
