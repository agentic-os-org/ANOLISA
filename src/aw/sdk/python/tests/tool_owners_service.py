"""Run with AW_TEST_BINARY pointing at a Service that accepts tool_sources."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from aw_sdk import AwError
from aw_sdk.sources import LanguageSource, SourceDenied
from source_fixture import read_provider_log
from test_source_mutation import start_aw_service, stop_service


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
        async with LanguageSource.create(
            endpoint=str(endpoint), target="app", replace_input=True, replace_result=True,
            withhold_result=True, native_tool_hooks={
                "tool.before": {"mode": "control", "effects": effects, "failure_actions": []}
            },
        ) as source:
            before = "native" if can_rewrite else "python"
            for wrong in (None, "python" if can_rewrite else "native"):
                async with source.session() as session:
                    with self.assertRaisesRegex(AwError, "^sdk_tool_source_mismatch$"):
                        await session.before_tool("run", {}, tool_source=wrong)
            self.assertEqual(read_provider_log(log), [])
            async with source.session() as session:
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
