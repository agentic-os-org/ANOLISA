"""Exercise the foreground factory with the pinned SDK and bundled CLI."""

import asyncio
from http.server import ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, HookMatcher

import native_worker as model

sys.path.insert(0, str(Path(__file__).resolve().parents[5] / "crates/aw-adapter/native/claude-sdk"))
import aw_claude
from aw_foreground import CheckedClient


class CompactionTests(unittest.IsolatedAsyncioTestCase):
    def bridge(self, *events):
        hooks = [dict(event=event, step="observe", budget_ms=1000, on_error="report",
                      assurance="best_effort", replace_result=False) for event in events]
        bridge = aw_claude.Bridge({"hooks": hooks}, launch_bound=False)
        launch = patch.object(aw_claude, "Bridge", return_value=bridge)
        launch.start()
        self.addCleanup(launch.stop)
        self.addCleanup(setattr, aw_claude, "_CLIENT_CREATED", False)
        bridge.ready = lambda: None
        bridge._transport = AsyncMock(return_value=(0, b""))
        return bridge

    async def test_observation_preserves_native_receive_first_and_queued_queries(self):
        self.bridge("compact.before")

        async def receive(client):
            yield "first"

        with (patch.object(ClaudeSDKClient, "connect", AsyncMock()),
              patch.object(ClaudeSDKClient, "disconnect", AsyncMock()),
              patch.object(ClaudeSDKClient, "query", AsyncMock()) as query,
              patch.object(ClaudeSDKClient, "receive_messages", receive)):
            async with aw_claude.create_client(ClaudeAgentOptions()) as client:
                self.assertEqual(await anext(client.receive_messages()), "first")
                await client.query("one")
                await client.query("two")
                self.assertEqual(query.await_count, 2)

    async def test_checked_turn_keeps_its_client_and_turn_identity(self):
        bridge = self.bridge("compact.before", "session.start")
        with (patch.object(ClaudeSDKClient, "connect", AsyncMock()),
              patch.object(ClaudeSDKClient, "disconnect", AsyncMock()),
              patch.object(ClaudeSDKClient, "query", AsyncMock())):
            async with aw_claude.create_client(ClaudeAgentOptions()) as client:
                self.assertIsInstance(client, CheckedClient)
                await client.query("one")
                await bridge.compact_callback({"hook_event_name": "PreCompact"}, None, {})
                self.assertEqual(bridge._transport.await_args.args[1]["turn_id"], bridge.turn_id)
                with self.assertRaises(RuntimeError):
                    await client.query("two")

    async def test_manual_compaction_composes_callback_before_local_summary(self):
        bridge = self.bridge("compact.before")
        native = []
        attempts = []

        async def existing(payload, call_id, context):
            native.append(payload["trigger"])
            return {}

        async def observe(hook, payload):
            attempts.append((len(model.REQUESTS), payload))
            return 0, b""

        bridge._transport = observe
        with (tempfile.TemporaryDirectory() as root, patch.object(model, "MODE", "precompact"),
              ThreadingHTTPServer(("127.0.0.1", 0), model.Handler) as server):
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                options = ClaudeAgentOptions(
                    cwd=root, model="claude-sonnet-4-6", setting_sources=[],
                    hooks={"PreCompact": [HookMatcher(hooks=[existing])]},
                    env={"HOME": root, "CLAUDE_CONFIG_DIR": root,
                         "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                         "ANTHROPIC_API_KEY": "fixture", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
                )
                async with aw_claude.create_client(options) as client:
                    for prompt in [str(i) + " x" * 2500 for i in range(8)] + ["/compact private"]:
                        await client.query(prompt)
                        async for _ in client.receive_response():
                            pass
                self.assertEqual(native, ["manual"])
                self.assertEqual(len(attempts), 1)
                before, report = attempts[0]
                self.assertLess(before, len(model.REQUESTS))
                self.assertEqual(report["compaction"]["trigger"], "manual")
                self.assertNotIn("turn_id", report)
                self.assertNotIn("private", str(report))
            finally:
                await asyncio.to_thread(server.shutdown)
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
