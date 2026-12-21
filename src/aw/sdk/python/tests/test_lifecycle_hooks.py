"""Check explicit lifecycle delivery through one language Source Session."""

import unittest

from aw_sdk import AwError
from aw_sdk.sources import source_capabilities
from source_fixture import fake_source


class LifecycleHooks(unittest.IsolatedAsyncioTestCase):
    async def test_retains_reasons_and_returns_stop_block(self) -> None:
        events = ["session.start", "turn.stop", "session.end"]
        caps = source_capabilities(events)
        self.assertEqual(caps["events"]["turn.stop"], ["observe", "block"])

        async def decide(event: str, payload: dict) -> dict:
            decision = "block" if event == "turn.stop" and payload["reason"] == "timeout" else "continue"
            return {"decision": decision, "coverage": "checked"}

        source, tasks = fake_source(decide, events=events)
        async with source.session("session") as session:
            self.assertEqual((await session.session_start())["decision"], "continue")
            blocked = await session.turn_stop("turn", "timeout", attempt_id="retry")
            self.assertEqual(blocked["decision"], "block")
            await session.session_end("cancelled")
        self.assertEqual(tasks[0].events, [
            ("session.start", {"session_id": "session"}),
            ("turn.stop", {"session_id": "session", "turn_id": "turn", "reason": "timeout", "attempt_id": "retry"}),
            ("session.end", {"session_id": "session", "reason": "cancelled"}),
        ])

    async def test_model_request_requires_explicit_immutable_input(self) -> None:
        event = "model.before_request"
        self.assertNotIn(event, source_capabilities()["events"])

        async def decide(name: str, payload: dict) -> dict:
            return {"decision": "block", "coverage": "checked"}

        source, tasks = fake_source(decide, events=[event])
        async with source.session("session") as session:
            options = dict(request_id="logical", model="test", api="anthropic-messages",
                           attempt=1, body=b"{}", turn_id="turn")
            for bad in ({"attempt": True}, {"attempt": 0}, {"attempt": 2**53},
                        {"body": bytearray()}, {"api": "custom"}):
                with self.assertRaises(AwError):
                    await session.before_model_request(**(options | bad))
            self.assertEqual((await session.before_model_request(**options))["decision"], "block")
        [(name, payload)] = tasks[0].events
        self.assertEqual(name, event)
        self.assertEqual(payload["turn_id"], "turn")
        self.assertNotIn("body", payload["model_request"])

    async def test_compaction_attempts(self) -> None:
        events = ["compact.before"]
        self.assertEqual(source_capabilities(events)["events"][events[0]], ["observe"])

        async def decide(event: str, payload: dict) -> dict:
            return {"decision": "continue", "coverage": "checked"}

        source, tasks = fake_source(decide, events=events)
        async with source.session("session") as session:
            self.assertIsNone(await session.compact_before(
                "manual", operation_id="one", context_revision="r", turn_id="t"
            ))
            await session.compact_before("unknown")
            await session.compact_before("unknown")
            with self.assertRaises(AwError):
                await session.compact_before("other")
        calls = tasks[0].events
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0], ("compact.before", {
            "session_id": "session", "turn_id": "t",
            "compaction": {"id": "one", "trigger": "manual", "context_revision": "r"},
        }))
        self.assertNotEqual(calls[1][1]["compaction"]["id"], calls[2][1]["compaction"]["id"])
