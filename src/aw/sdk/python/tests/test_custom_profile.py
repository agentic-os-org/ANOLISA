"""Exercise the SDK wire effects using fingerprinted application functions."""

import asyncio

from aw_sdk.profile_source import function_code_sha256
from aw_sdk.sources import SourceDenied
from test_profile_eval import field
from test_profile_source import BLOCK, CONTINUE, ProfileFixture, tool_target


class CustomProfileTests(ProfileFixture):
    async def test_sync_and_async_tools_adopt_only_approved_effects(self) -> None:
        calls = []

        def sync(payload):
            calls.append(payload["command"])
            return "private"

        async def coroutine(payload):
            return sync(payload)

        self.module.sync, self.module.coroutine = sync, coroutine
        targets = [
            tool_target(
                fn.__name__,
                call=shape,
                result=field("result"),
                code_sha256=function_code_sha256(fn),
            )
            for fn, shape in ((sync, "sync"), (coroutine, "async"))
        ]

        async def handler(event, payload):
            if event == "tool.after":
                self.assertEqual(payload["result"], "private")
                return {**CONTINUE, "replaced_result": "public"}
            if payload["input"]["command"] == "deny":
                return BLOCK
            return {**CONTINUE, "updated_input": {"command": "approved"}}

        profile = await self.activate(
            targets,
            handler,
            origin="custom",
            routes=[
                {"event": "tool.before", "replace_input": True, "on_error": "block"},
                {"event": "tool.after", "replace_result": True},
            ],
        )
        async with profile.request():
            for fn in (
                lambda payload: asyncio.to_thread(self.module.sync, payload),
                self.module.coroutine,
            ):
                with self.assertRaises(SourceDenied):
                    await fn({"command": "deny"})
                self.assertEqual(await fn({"command": "raw"}), "public")
        self.assertEqual(calls, ["approved", "approved"])
