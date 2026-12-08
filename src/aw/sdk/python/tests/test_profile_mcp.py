"""Exercise the builtin MCP profile against native client call shapes."""

import io
import json
from contextlib import redirect_stdout
from inspect import signature
from pathlib import Path

from aw_sdk import AwError
from aw_sdk._profile_eval import CallFields
from aw_sdk._profile_patch import function_code_sha256
from aw_sdk.sources import SourceDenied, SourceResultWithheld
from test_profile_source import BLOCK, CONTINUE, MODULE, ProfileFixture


class McpProfileTests(ProfileFixture):
    def seam(self, client_type):
        self.module.ClientSession = client_type
        builtin = Path(__file__).resolve().parents[3] / (
            "crates/aw-contracts/src/instrumentation/builtin/mcp.client.python.json"
        )
        (seam,) = json.loads(builtin.read_bytes())["targets"]
        seam.update(
            module=MODULE, code_sha256=function_code_sha256(client_type.call_tool)
        )
        return seam

    def test_isolation_preserves_omitted_keyword_until_rewrite(self):
        def call_tool(name, arguments=None):
            pass

        fields = CallFields(signature(call_tool), False, ("echo",), {})
        binding = {"from": "kwarg.arguments", "codec": "json", "optional": True}
        fields.isolate_input(binding)
        self.assertEqual(fields.read(binding), {})
        self.assertEqual((fields.args, fields.kwargs), (("echo",), {}))
        fields.write_input(binding, {"command": "supplied"})
        self.assertEqual(fields.kwargs, {"arguments": {"command": "supplied"}})

    async def test_mcp_client_before_and_after_contract(self) -> None:
        calls = []

        class ClientSession:
            async def call_tool(self, name, arguments=None):
                calls.append((name, arguments))
                return {
                    "content": [{"type": "text", "text": "secret"}],
                    "isError": False,
                }

        async def handler(event, payload):
            if event == "tool.before":
                if payload["name"] in ("default", "supply"):
                    self.assertEqual(payload["input"], {})
                    if payload["name"] == "default":
                        return CONTINUE
                if payload["input"].get("command") == "deny":
                    return BLOCK
                return {**CONTINUE, "updated_input": {"command": "approved"}}
            if payload["name"] == "outage":
                raise AwError("provider_unavailable")
            self.assertEqual(payload["result"], "secret")
            return {**CONTINUE, "replaced_result": "masked"}

        original = {"command": "original"}
        output = io.StringIO()
        with redirect_stdout(output):
            profile = await self.activate(
                [self.seam(ClientSession)],
                handler,
                routes=[
                    {
                        "event": "tool.before",
                        "replace_input": True,
                        "on_error": "block",
                    },
                    {
                        "event": "tool.after",
                        "replace_result": True,
                        "on_error": "withhold_result",
                    },
                ],
            )
            async with profile.request():
                client = ClientSession()
                with self.assertRaises(SourceDenied):
                    await client.call_tool("echo", {"command": "deny"})
                self.assertEqual(calls, [])
                await client.call_tool("default")
                await client.call_tool(name="supply")
                self.assertEqual(calls.pop(0), ("default", None))
                self.assertEqual(calls.pop(0), ("supply", {"command": "approved"}))
                result = await client.call_tool(name="echo", arguments=original)
                self.assertEqual(
                    result,
                    {"content": [{"type": "text", "text": "masked"}], "isError": False},
                )
                with self.assertRaises(SourceResultWithheld) as caught:
                    await client.call_tool("outage", original)
                self.assertTrue(caught.exception.tool_executed)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(original, {"command": "original"})
        self.assertEqual(
            calls,
            [("echo", {"command": "approved"}), ("outage", {"command": "approved"})],
        )

    async def empty_result(self, on_error, *, replace_result=False):
        result = {"content": []}
        calls = []
        observations = []

        class ClientSession:
            async def call_tool(self, name, arguments=None):
                calls.append(name)
                return result

        async def observe(event, payload):
            observations.append(payload)
            return CONTINUE

        profile = await self.activate(
            [self.seam(ClientSession)],
            observe,
            routes=[
                {
                    "event": "tool.after",
                    "on_error": on_error,
                    "replace_result": replace_result,
                    "event_tools": ["native:sdk:*"],
                    "step_tools": ["native:sdk:empty"],
                },
                {
                    "event": "tool.after",
                    "on_error": "withhold_result",
                    "event_tools": ["native:sdk:echo"],
                    "step_tools": ["*"],
                },
                {
                    "event": "tool.after",
                    "on_error": "withhold_result",
                    "event_tools": ["*"],
                    "step_tools": ["native:sdk:echo"],
                },
            ],
        )
        async with profile.request():
            call = ClientSession().call_tool("empty")
            if on_error == "report":
                delivered = await call
                self.assertEqual(delivered, result)
                if not replace_result:
                    self.assertIs(delivered, result)
                self.assertIsNone(observations[-1]["result"])
                self.assertEqual(observations[-1]["name"], "empty")
            else:
                with self.assertRaises(SourceResultWithheld) as raised:
                    await call
                self.assertTrue(raised.exception.tool_executed)
        self.assertEqual(calls, ["empty"])

    async def test_observe_reports_missing_text_and_delivers_empty_result(self):
        await self.empty_result("report")

    async def test_replace_result_reports_missing_text_and_delivers_empty_result(self):
        await self.empty_result("report", replace_result=True)

    async def test_withhold_on_missing_text_after_execution(self):
        await self.empty_result("withhold_result")

    async def test_custom_required_json_result_reports_missing_field(self):
        calls = []
        observations = []

        class ClientSession:
            async def call_tool(self, name, arguments):
                calls.append(name)
                return {"status": "ok"}

        async def observe(event, payload):
            observations.append(payload)
            return CONTINUE

        seam = self.seam(ClientSession)
        del seam["hooks"]["tool.before"]
        del seam["fields"]["input"]["optional"]
        seam["fields"]["result"] = {"from": "result.value", "codec": "json"}
        profile = await self.activate(
            [seam],
            observe,
            origin="custom",
            routes=[{"event": "tool.after", "on_error": "report"}],
        )
        async with profile.request():
            with self.assertRaisesRegex(
                AwError, "^source_profile_field_missing$"
            ) as caught:
                await ClientSession().call_tool("echo", {})
        self.assertTrue(caught.exception.tool_executed)
        self.assertEqual(calls, ["echo"])
        self.assertEqual(observations, [])
