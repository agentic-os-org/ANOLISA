"""Exercise both resident entrypoints with the same process and SDK stubs."""

import asyncio
from importlib import import_module
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from claude_fixture import sdk_stubs


class ClaudeProcessOwnership(unittest.TestCase):
    def setUp(self):
        self.options = self.enterContext(sdk_stubs())
        # Parent package attributes can outlive a previous SDK stub context.
        aw_claude = import_module("aw_sdk_claude._native.aw_claude")
        aw_resident = import_module("aw_sdk_claude._native.aw_resident")

        self.resident = aw_resident
        self.create_client = aw_claude.create_client
        config = Path(self.enterContext(tempfile.TemporaryDirectory())) / "hooks.json"
        config.write_text(json.dumps({
            "executable": "aw", "binding": "test", "ready_path": "ready",
            "ready_token": "token", "resident_policy_reload": True, "hooks": [],
        }))
        self.enterContext(patch.dict(os.environ, AW_CLAUDE_CONFIG=str(config)))
        self.enterContext(patch.object(aw_resident.Bridge, "ready"))
        self.enterContext(patch.object(aw_resident.Scope, "ready", AsyncMock()))
        self.enterContext(patch.object(aw_resident, "_poisoned", False))
        self.kill = self.enterContext(patch("os.killpg"))

    async def exercise(self, fault, *, launched=False):
        result = self.resident.ResultMessage()

        async def messages(client):
            yield result

        sdk = self.resident.ClaudeSDKClient
        with (
            patch.object(sdk, "receive_messages", messages, create=True),
            patch.object(sdk, "disconnect", AsyncMock(), create=True) as disconnect,
        ):
            client, sibling = (self.create_client(self.options()) for _ in range(2))
            for task in (client, sibling):
                task._aw_state = "connected"
                task._aw_task_started = True
            bridge = client._aw_bridge
            bridge.scope.release = AsyncMock()
            client.interrupt = AsyncMock()
            if fault == "disconnect":
                disconnect.side_effect = TimeoutError(fault)
                with self.assertRaisesRegex(TimeoutError, fault):
                    await client.disconnect()
                bridge.scope.release.assert_not_awaited()
                disconnect.side_effect = None
            else:
                bridge.invocations.pending["callback"] = object()
                if fault == "interrupt":
                    client.interrupt.side_effect = TimeoutError(fault)
                bridge.invocations.drain = AsyncMock(side_effect=[TimeoutError("drain"), None])
                with self.assertRaisesRegex(TimeoutError, fault):
                    await anext(client.receive_response())
                self.assertTrue(bridge.failure)
                self.assertFalse(client._aw_query_finished)
                with self.assertRaisesRegex(RuntimeError, "previous response"):
                    await client.query("another")
                bridge.invocations.pending.clear()
                await client.disconnect()
                bridge.scope.release.assert_awaited_once()
            client.interrupt.assert_awaited_once()
            disconnect.assert_awaited_once()
            self.assertFalse(client._aw_live)
            if not launched:
                self.kill.assert_not_called()
                self.assertFalse(self.resident._poisoned)
                self.assertEqual([item async for item in sibling.receive_response()], [result])
                await sibling.disconnect()

    def test_prepared_host_preserves_siblings_and_withholds_failed_results(self):
        asyncio.run(self.resident.prepare_native())
        for fault in ("interrupt", "drain", "disconnect"):
            with self.subTest(fault=fault):
                self.kill.reset_mock()
                asyncio.run(self.exercise(fault))

    def test_launcher_retains_group_cleanup(self):
        for fault in ("interrupt", "drain", "disconnect"):
            def worker(*args, **kwargs):
                asyncio.run(self.exercise(fault, launched=True))

            with (
                self.subTest(fault=fault),
                patch.object(sys, "argv", ["aw_claude", "-m", "worker"]),
                patch.object(self.resident.runpy, "run_module", side_effect=worker),
            ):
                self.kill.reset_mock()
                if fault == "disconnect":
                    with self.assertRaisesRegex(RuntimeError, "unclosed or failed"):
                        self.resident.main()
                else:
                    self.resident.main()
                self.kill.assert_called_once_with(os.getpgrp(), signal.SIGKILL)
