"""Native and Python callback ownership through the public SDK."""

from __future__ import annotations

from collections.abc import AsyncIterator
import unittest
from unittest.mock import patch

from aw_sdk import AwError
from aw_sdk.sources import LanguageSource
from aw_sdk.transport import register_sdk_command


def source(**options: object) -> LanguageSource:
    return LanguageSource.create(endpoint="/tmp/unused.sock", target="app", **options)


def native_hooks() -> dict:
    return {"tool.before": {"mode": "observe", "effects": ["observe"], "failure_actions": []}}


class RegistrationTests(unittest.TestCase):
    def test_registration_copies_native_and_projects_only_declared_tools(self) -> None:
        native = native_hooks()
        client = source(
            native_tool_hooks=native, events=["input.submit", "tool.before"], replace_input=True
        )
        native["tool.before"]["effects"].append("block")
        command = register_sdk_command(client.instance)
        first, second = command["tool_sources"]
        self.assertEqual(first["hooks"], native_hooks())
        self.assertEqual([first["source_id"], second["source_id"]], ["native", "python"])
        self.assertEqual(second["hooks"], {"tool.before": {
            "mode": "control", "effects": ["observe", "block", "replace_input"],
            "failure_actions": [],
        }})
        for document in (first, second):
            self.assertEqual(document["version"], "aw-source-capability/v1alpha1")
            self.assertEqual(document["kind"], document["source_id"])
            self.assertEqual(document["contract"], "aw-hook-source/v1")

    def test_only_fixed_required_registrations_can_opt_in(self) -> None:
        for options in ({"availability": "native_fallback"}, {"reloadable": True}):
            with self.assertRaisesRegex(AwError, "^sdk_tool_sources_unsupported$"):
                source(native_tool_hooks=native_hooks(), **options)


class OwnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.routes = {"hooks": [
            {"event": "tool.before", "step": "guard"},
            {"event": "tool.after", "step": "filter"},
        ]}
        self.requests = []

        async def rpc(endpoint: str, identity: dict, operation: dict, timeout: int) -> dict:
            self.requests.append(operation)
            responses = {
                "open_scope": {"instance_id": "child"},
                "scope_policy": self.routes,
                "acknowledge_scope": {},
                "sdk_callback": {"code": 0, "stdout": [], "stderr": []},
                "release_instance": {},
            }
            return {"result": responses[operation["method"]]}

        self.enterContext(patch("aw_sdk.client.rpc", rpc))

    def client(self, **options: object) -> LanguageSource:
        client = source(**options)
        client.instance.state = "ready"
        client.instance.connection = {"handle": {"binding": {"instance_id": "app"}}, "identity": {}}
        return client

    def inputs(self) -> list[dict]:
        return [r["native_input"] for r in self.requests if r["method"] == "sdk_callback"]

    async def test_legacy_sessions_stay_lazy_and_untagged(self) -> None:
        client = self.client()
        self.assertNotIn("tool_sources", register_sdk_command(client.instance))
        async with client.session() as session:
            self.assertFalse(self.requests)
            call_id, data, _ = await session.before_tool("run", {})
            await session.after_tool("run", data, "ok", call_id=call_id)
            self.assertIsNone(session.tool_owners)
        self.assertEqual(len(self.inputs()), 2)
        for payload in self.inputs():
            self.assertNotIn("aw_tool_source", payload)

    async def test_scope_freezes_assignments_before_dispatch(self) -> None:
        self.routes["tool_owners"] = {"tool.before": "native", "tool.after": "python"}
        client = self.client(native_tool_hooks=native_hooks())
        async with client.session() as session:
            owners = session.tool_owners
            self.assertEqual(owners, self.routes["tool_owners"])
            with self.assertRaises(TypeError):
                owners["tool.before"] = "python"
            self.routes["tool_owners"]["tool.before"] = "python"
            self.assertEqual(owners["tool.before"], "native")
            call_id, data, _ = await session.before_tool("run", {}, tool_source="native")
            await session.after_tool("run", data, "ok", call_id=call_id, tool_source="python")
        self.assertEqual([i["aw_tool_source"] for i in self.inputs()], ["native", "python"])
        self.assertEqual([i["call_id"] for i in self.inputs()], [call_id, call_id])

    async def test_after_only_rejects_automatic_tools_before_installation(self) -> None:
        self.routes["hooks"] = [{"event": "tool.after", "step": "filter"}]
        self.routes["tool_owners"] = {"tool.after": "python"}
        client = self.client(native_tool_hooks=native_hooks())
        executed = []

        class App:
            async def prompt(self, text: str) -> str:
                return text

            def run(self, data: dict) -> str:
                executed.append(data)
                return "ok"

            async def stream(self, data: dict) -> AsyncIterator[str]:
                yield self.run(data)

        app = App()
        async with client.session() as session:
            self.assertEqual(session.tool_owners, {"tool.after": "python"})
            for tool in (app.run, app.stream):
                with self.assertRaisesRegex(AwError, "^sdk_tool_sources_unsupported$"):
                    session.wrap_tool(tool, extract_call_id=lambda _: "known")
            with patch("aw_sdk.sources.patch_method") as install:
                with self.assertRaisesRegex(AwError, "^sdk_tool_sources_unsupported$"):
                    session.instrument(app, input_methods=["prompt"], tool_methods=["run"])
                install.assert_not_called()
            self.assertFalse(executed)
            self.assertFalse(self.inputs())
            session.instrument(app, input_methods=["prompt"])
            self.assertEqual(await app.prompt("hello"), "hello")
            self.assertEqual(self.inputs(), [])
            reply = await session.after_tool("run", {}, "ok", call_id="known", tool_source="python")
            self.assertEqual(reply["coverage"], "checked")
            self.assertEqual(len(self.inputs()), 1)

    async def test_missing_or_wrong_callback_never_starts_an_event(self) -> None:
        self.routes["tool_owners"] = {"tool.before": "native", "tool.after": "python"}
        client = self.client(native_tool_hooks=native_hooks())
        async with client.session() as session:
            for wrong in (None, "python"):
                with self.assertRaisesRegex(AwError, "^sdk_tool_source_mismatch$"):
                    await session.before_tool("run", {}, tool_source=wrong)
            with self.assertRaisesRegex(AwError, "^sdk_tool_source_mismatch$") as caught:
                await session.after_tool("run", {}, "ok", call_id="one", tool_source="native")
            self.assertTrue(caught.exception.tool_executed)
        self.assertFalse(self.inputs())

    async def test_bad_assignments_release_before_acknowledgement(self) -> None:
        client = self.client(native_tool_hooks=native_hooks())
        for owners in (
            None,
            {"tool.before": "native"},
            {"tool.before": "js", "tool.after": "python"},
            {"tool.before": "native", "tool.after": "native"},
        ):
            self.requests.clear()
            if owners is not None:
                self.routes["tool_owners"] = owners
            with self.assertRaisesRegex(AwError, "^sdk_tool_source_incomplete$"):
                async with client.session():
                    self.fail("an invalid owner must prevent entry")
            self.assertEqual([r["method"] for r in self.requests], [
                "open_scope", "scope_policy", "release_instance",
            ])
            self.assertFalse(client.instance.tasks)

    async def test_unselected_tools_keep_opaque_arguments_results_and_exceptions(self) -> None:
        self.routes["hooks"] = [
            {"event": "tool.before", "step": "guard",
             "event_tools": ["read", "write"], "step_tools": ["native:sdk:read"]},
            {"event": "tool.after", "step": "filter", "on_error": "withhold_result",
             "event_tools": ["native:sdk:*"], "step_tools": ["write"]},
        ]
        client = self.client(withhold_result=True)
        async with client.session() as session:
            await session.prepare()
            self.requests.clear()
            value = {"opaque": object()}
            call_id, data, decision = await session.before_tool("other", value)
            self.assertIs(data, value)
            self.assertEqual(decision["coverage"], "checked")
            reply = await session.after_tool("other", value, value, call_id=call_id)
            self.assertEqual(reply["coverage"], "checked")
            options = {"name": "other", "extract_input": self.fail, "extract_result": self.fail}
            native = session.wrap_tool(lambda arg: arg, **options)
            self.assertIs(await native(value), value)
            custom = session.wrap_tool(lambda arg: arg, snapshot_arg=bytearray, **options)
            request = bytearray(b"first")
            captured = await custom(arg=request)
            request[:] = b"second"
            self.assertEqual(captured, b"first")
            failure = RuntimeError("native failure")

            def fail(_: dict) -> None:
                raise failure

            with self.assertRaises(RuntimeError) as raised:
                await session.wrap_tool(fail, **options)(value)
            self.assertIs(raised.exception, failure)

            async def stream(arg: dict) -> AsyncIterator[dict]:
                yield arg

            seen = [item async for item in session.wrap_tool(stream, **options)(value)]
            self.assertIs(seen[0], value)
            self.assertFalse(self.requests)
            self.assertIs(await session.wrap_tool(lambda _: value, name="read")({}), value)

            def write(arg: dict) -> str:
                arg["key"] = "changed"
                return "done"

            wrapped = session.wrap_tool(write, extract_input=lambda arg: arg)
            self.assertEqual(await wrapped({"key": "original"}), "done")
            self.assertEqual(self.inputs()[-1]["input"], {"key": "original"})
            self.assertEqual([(i["event"], i["name"]) for i in self.inputs()], [
                ("tool.before", "read"), ("tool.after", "write"),
            ])

    async def test_shadow_and_implicit_observer_still_open_their_phase(self) -> None:
        self.routes["hooks"] = [
            {"event": "tool.before", "step": "guard",
             "shadow": {"only": True, "step_tools": ["run"]}},
            {"event": "tool.after", "step": "$aw.observe"},
        ]
        async with self.client().session() as session:
            for name in ("other", "run"):
                await session.wrap_tool(lambda _: "done", name=name)({})
            self.assertEqual([i["event"] for i in self.inputs()], [
                "tool.after", "tool.before", "tool.after",
            ])

    async def test_local_coverage_follows_each_reloaded_phase_without_dispatch(self) -> None:
        client = self.client(reloadable=True)
        for event in (None, "tool.before", "tool.after", None):
            self.routes["hooks"] = [
                {"event": event, "step": "guard", "event_tools": ["run"], "step_tools": ["write"]}
            ] if event else []
            async with client.session() as session:
                self.requests.clear()
                call_id, _, decision = await session.before_tool("read", {})
                reply = await session.after_tool("read", {}, "ok", call_id=call_id)
                self.assertEqual(
                    decision["coverage"], "checked" if event == "tool.before" else "not_configured"
                )
                self.assertEqual(
                    reply["coverage"], "checked" if event == "tool.after" else "not_configured"
                )
                self.assertEqual(await session.wrap_tool(lambda _: "ok", name="read")({}), "ok")
                self.assertFalse(self.requests)
