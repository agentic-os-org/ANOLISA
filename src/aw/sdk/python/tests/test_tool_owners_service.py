"""Run with AW_TEST_BINARY pointing at a Service that accepts tool_sources."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aw_sdk import AwError
from aw_sdk.sources import LanguageSource, SourceDenied
from source_fixture import read_provider_log
from test_source_mutation import start_aw_service, stop_service


@unittest.skipUnless("AW_TEST_BINARY" in os.environ, "requires AW_TEST_BINARY")
class ToolOwnerServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_preference_and_wrapper_fallback(self) -> None:
        for can_rewrite in (True, False):
            with self.subTest(can_rewrite=can_rewrite):
                with tempfile.TemporaryDirectory(prefix="aw-tools-", dir="/tmp") as tmp:
                    service, endpoint, log = start_aw_service(Path(tmp))
                    try:
                        await self.check_callbacks(endpoint, log, can_rewrite)
                    finally:
                        stop_service(service)

    async def check_callbacks(self, endpoint: Path, log: Path, can_rewrite: bool) -> None:
        effects = ["observe", "block"] + (["replace_input"] if can_rewrite else [])
        config = json.loads((log.parent / "aw.json").read_text())
        for event in ("tool.before", "tool.after"):
            config["spec"]["events"][event]["match"] = {"tools": ["native:sdk:run"]}
        async with LanguageSource.create(
            endpoint=str(endpoint), target="app", config=json.dumps(config),
            replace_input=True, replace_result=True,
            withhold_result=True, native_tool_hooks={
                "tool.before": {"mode": "control", "effects": effects, "failure_actions": []}
            },
        ) as source:
            before = "native" if can_rewrite else "python"
            async with source.session() as session:
                with patch.object(session.task, "call", side_effect=AssertionError("unexpected IPC")):
                    for wrong in (None, "python" if can_rewrite else "native"):
                        with self.assertRaisesRegex(AwError, "^sdk_tool_source_mismatch$"):
                            await session.before_tool("run", {}, tool_source=wrong)
                    for caller in ("native", "python", None):
                        call_id, data, decision = await session.before_tool("other", {}, tool_source=caller)
                        reply = await session.after_tool(
                            "other", data, object(), call_id=call_id, tool_source=caller
                        )
                        self.assertEqual(decision["coverage"], "checked" if caller == before else "not_configured")
                        self.assertEqual(reply["coverage"], "checked" if caller == "python" else "not_configured")
                self.assertEqual(read_provider_log(log), [])
                owners = session.tool_owners
                self.assertEqual(owners, {"tool.before": before, "tool.after": "python"})
                executed = []

                async def wrapped(data: dict, call_id: str) -> str:
                    if owners["tool.before"] == "python":
                        _, data, _ = await session.before_tool(
                            "run", data, call_id=call_id, tool_source="python"
                        )
                    executed.append(data["command"])
                    reply = await session.after_tool(
                        "run", data, data["command"], call_id=call_id, tool_source="python"
                    )
                    return reply.get("replaced_result", data["command"])

                async def invoke(command: str, call_id: str) -> str:
                    data = {"command": command}
                    if owners["tool.before"] == "native":
                        _, data, _ = await session.before_tool(
                            "run", data, call_id=call_id, tool_source="native"
                        )
                    return await wrapped(data, call_id)

                with self.assertRaises(SourceDenied):
                    await invoke("rewrite-to-deny", "denied")
                self.assertEqual(executed, [])
                self.assertEqual(await invoke("raw:SECRET", "allowed"), "safe:[REDACTED]")
                self.assertEqual(executed, ["safe:SECRET"])
                self.assertEqual([e["op"] for e in read_provider_log(log)], [
                    "rewrite", "guard", "rewrite", "guard", "filter",
                ])


if __name__ == "__main__":
    unittest.main()
