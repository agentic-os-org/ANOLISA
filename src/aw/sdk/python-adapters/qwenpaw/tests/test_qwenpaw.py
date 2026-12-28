"""Exercise packaged middleware ordering with dependency-free native DTO stand-ins."""

import asyncio
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
import gc
import importlib
import json
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import weakref

from native_fixture import Response, native_modules


class Middleware(unittest.IsolatedAsyncioTestCase):
    async def test_reviewed_stream_preserves_text_before_native_context_pruning(self) -> None:
        @dataclass
        class Entry:
            final_response: Response
            stream: Mock
            end_state: str = "success"
            background_task: None = None

        class Coordinator(Mock):
            async def _finalize_completed(self, entry: Entry) -> Response:
                return entry.final_response

            _supervise = _finalize_completed

        class Chunk(SimpleNamespace):
            model_validate = classmethod(lambda cls, values: cls(**values))

        snapshots = []

        def snapshot_copy(self, **_):
            copied = deepcopy(self)
            snapshots.append(weakref.ref(copied))
            return copied

        with native_modules(), patch.dict(sys.modules, {
            "agentscope._utils._common": SimpleNamespace(_json_loads_with_repair=lambda text, _: json.loads(text)),
            "aw_sdk_qwenpaw._native.aw_scope": SimpleNamespace(Scope=Mock()),
        }), patch.object(Response, "model_copy", snapshot_copy, create=True):
            sys.modules["agentscope.tool"]._toolkit = Mock()
            sys.modules["agentscope.tool"].ToolChunk = Chunk
            native = importlib.import_module("aw_sdk_qwenpaw._native.aw_native")
            plugin = importlib.import_module("aw_sdk_qwenpaw._native.plugin")
            self.enterContext(patch.dict(plugin.final_chunk.__globals__, ToolChunk=Chunk))
            coordinator = Coordinator(_aw_resident_bound=False, _completion_handlers=[],
                                      _offloaded_handlers=[], _run_tool_with_hooks=AsyncMock())
            native.bind_coordinator(coordinator)
            agent = Mock()
            agent.toolkit.check_tool_available = AsyncMock(return_value=SimpleNamespace(is_mcp=False, input_schema={}))
            hook = {"event": "tool.after", "step": "mask", "replace_result": True, "on_error": "withhold_result"}
            owner = native.ResidentMiddleware({"hooks": [hook]}, plugin.AwToolMiddleware, None)
            owner.agent = agent
            owner.lease = SimpleNamespace(redact=lambda value: value)
            owner.scope = Mock(invocation_limit=1, register=AsyncMock(), finish=AsyncMock())
            retired = []
            retire = owner.retire

            async def keep_cached(invocation):
                await retire(invocation)
                retired.append(invocation)

            owner.retire = keep_cached
            call = Response(id="one", name="shell", input="{}")

            async def review(payload: dict) -> tuple[int, bytes, bytes]:
                result = payload["tool_response"]
                self.assertEqual(result["content"][0]["text"], raw)
                if raw == safe:
                    return 0, b"", b""
                result["content"][0]["text"] = safe
                return 0, json.dumps({"aw_replacement": result}).encode(), b""

            async def execute(tool_call: Response):
                yield Chunk(content=[{"text": raw}])
                entry = Entry(Response(id="one", state="success", content=[{"text": raw}]), AsyncMock())
                await coordinator._run_tool_with_hooks(None, tool_call, entry)
                terminal = await coordinator._finalize_completed(entry)
                self.assertEqual(terminal.content[0]["text"], safe)
                if len(safe) > 50_000:
                    terminal.content[0]["text"] = safe[:50_000] + "<<<TRUNCATED>>>"
                if replace_terminal:
                    terminal = Response(state="denied", content=[{"text": "denied"}])
                yield terminal

            scalars = ['"hello"', '"hello"\n', "9007199254740993", "9007199254740993\n"]
            cases = scalars + ["SENSITIVE\n" + value for value in scalars]
            cases += [header + "\n" + "B" * 50_000 for header in ("p4-line-1", "SENSITIVE")]
            for raw in cases:
                safe = raw.replace("SENSITIVE", "[MASKED!]")
                for replace_terminal in (False, True):
                    with self.subTest(prefix=raw[:24], replace_terminal=replace_terminal), patch.object(
                        plugin.AwToolMiddleware, "_invoke", side_effect=review
                    ) as invoke:
                        chunk, result = [v async for v in owner.on_acting(agent, {"tool_call": call}, execute)]
                        invoke.assert_awaited_once()
                        self.assertIsInstance(chunk, Chunk)
                        self.assertTrue(chunk.is_last)
                        expected = "denied" if replace_terminal else safe
                        self.assertEqual(chunk.content[0]["text"], expected)
                        if len(expected) > 50_000:
                            expected = expected[:50_000] + "<<<TRUNCATED>>>"
                        self.assertEqual(result.content[0]["text"], expected)
                        gc.collect()
                        self.assertIsNone(retired[-1].reviewed_response)
                        self.assertIsNone(snapshots[-1]())

            raw = "p4-line-1\n" + "B" * 50_000
            safe = raw
            replace_terminal = False
            owner.scope.finish = AsyncMock(side_effect=RuntimeError("finish unavailable"))
            with patch.object(plugin.AwToolMiddleware, "_invoke", side_effect=review):
                with self.assertRaises(RuntimeError):
                    [v async for v in owner.on_acting(agent, {"tool_call": call}, execute)]
            gc.collect()
            self.assertIsNone(retired[-1].reviewed_response)
            self.assertIsNone(snapshots[-1]())

    async def test_first_reply_observes_each_session_before_work_across_agents(self):
        with native_modules():
            native = importlib.import_module("aw_sdk_qwenpaw._native.sdk")
            started = []
            hook = {"event": "session.start", "step": "start"}
            async def invoke(_hook, payload):
                self.assertEqual(payload["seam"], "on_reply")
                started.append(payload["session_id"])
                return 0, b"", b""

            task = SimpleNamespace(routes={"hooks": [hook]}, fallback=False, invoke_native=invoke,
                                   close_attachment=AsyncMock())
            plugin = native.QwenPawPlugin(SimpleNamespace(task=AsyncMock(return_value=task), close=Mock()))
            api = Mock()
            plugin.register(api)
            factory = api.register_middleware.call_args.args[0]
            for session, expected in [("one", ["one"]), ("two", ["one", "two"]), ("one", ["one", "two"])]:
                async def reply():
                    self.assertEqual(started, expected)
                    yield "text"

                agent = SimpleNamespace(state=SimpleNamespace(session_id=session))
                result = [value async for value in factory(None, None).on_reply(agent, {}, reply)]
                self.assertEqual(result, ["text"])

    async def test_empty_session_start_route_admits_only_the_first_tool_free_reply(self):
        with native_modules(), patch.dict(sys.modules, {
            "agentscope._utils._common": SimpleNamespace(_json_loads_with_repair=json.loads),
            "aw_sdk_qwenpaw._native.aw_scope": SimpleNamespace(Scope=Mock()),
        }):
            sys.modules["agentscope.tool"]._toolkit = Mock()
            native = importlib.import_module("aw_sdk_qwenpaw._native.after_resident")
            events = {"session.start": ["observe"], "tool.after": ["observe"]}
            plugin = Mock(input_enabled=False, attach_timeout_ms=1000)
            plugin.instance.capabilities = {"events": events}
            agent = SimpleNamespace(state=SimpleNamespace(session_id="one"))
            task = Mock(routes={"hooks": [{"event": "tool.after"}], "policy_revision": "revision"},
                        call=AsyncMock(return_value={"invocations_per_binding": 1}),
                        watch_scope=AsyncMock(return_value=Mock()), binding={"instance_id": "scope"})
            admission = Mock(task=task, prepare_attached=AsyncMock(), close=AsyncMock())

            async def reply():
                yield "text"

            with (patch.object(native, "Admission", return_value=admission),
                  patch.object(native.DeferredResident, "check_seams")):
                middleware = native.DeferredResident({"deferred_plugin": plugin, "hooks": []}, None, None)
                for session, count in [("one", 1), ("one", 1), ("two", 2)]:
                    agent.state.session_id = session
                    result = [item async for item in middleware.on_reply(agent, {}, reply)]
                    self.assertEqual(result, ["text"])
                    self.assertEqual(admission.prepare_attached.await_count, count)
            task.invoke_native.assert_not_called()

    async def test_resident_stream_adopts_the_result_and_keeps_local_invocation_ownership(self):
        class Call(Response):
            def model_copy(self, **_):
                return Call(**deepcopy(self.values))

        class Chunk(SimpleNamespace):
            model_validate = classmethod(lambda cls, values: cls(**values))

        with native_modules(), patch.dict(sys.modules, {
            "agentscope._utils._common": SimpleNamespace(_json_loads_with_repair=lambda text, _: json.loads(text)),
            "aw_sdk_qwenpaw._native.aw_scope": SimpleNamespace(Scope=Mock()),
        }):
            sys.modules["agentscope.tool"]._toolkit = Mock()
            sys.modules["agentscope.tool"].ToolChunk = Chunk
            sys.modules["agentscope.message"].ToolResultState.ERROR = "error"
            native = importlib.import_module("aw_sdk_qwenpaw._native.after_resident")
            resident = importlib.import_module("aw_sdk_qwenpaw._native.aw_resident")
            # Previously imported functions retain the framework DTOs from their first load.
            self.enterContext(patch.dict(resident.final_chunk.__globals__, ToolChunk=Chunk,
                                         ToolResultState=sys.modules["agentscope.message"].ToolResultState))
            agent = Mock()
            agent.toolkit.check_tool_available = AsyncMock(return_value=SimpleNamespace(is_mcp=False, input_schema={}))
            call = Call(name="shell", id="one", input="{}")
            original = Response(id="one", state="ok", content=["native"])
            reviewed = Response(id="one", state="ok", content=["reviewed"])
            for mode in ("best_effort", "enforce"):
                plugin = Mock(tool_policy={"tool.after": {mode: ["*"]}})
                plugin.instance.availability = "native_fallback" if mode == "best_effort" else "required"
                for state in ("pending", "service_lost", "ready"):
                    with self.subTest(mode=mode, state=state):
                        plugin.instance.state = "starting" if state == "pending" else "ready"
                        hook = {"event": "tool.after", "assurance": mode, "step": "mask",
                                "replace_result": True, "on_error": "report"}
                        evaluator = Mock(return_value=Mock(_run=AsyncMock(return_value=reviewed)))
                        owner = native.DeferredResident({"deferred_plugin": plugin, "hooks": [hook]}, evaluator, None)
                        owner.check = Mock()
                        owner.session = "one"
                        owner.lease = SimpleNamespace(redact=lambda value: value)
                        owner.scope.ensure = AsyncMock(side_effect=TimeoutError() if state != "ready" else None)
                        owner.scope.register = AsyncMock(return_value=True)
                        owner.scope.finish = AsyncMock()
                        if state == "ready":
                            owner.scope.invocation_limit = 1

                        async def execute(**_):
                            invocation = resident.current_call.get()
                            self.assertIsNotNone(invocation)
                            await owner.prepare_dispatch(invocation, "{}")
                            self.assertEqual(invocation.local_only, state != "ready")
                            yield Chunk(state="stream", content=["native"])
                            terminal = await owner.hooks(invocation, "tool.after", original)
                            invocation.native_done = True
                            yield terminal

                        result = [x async for x in owner.on_acting(agent, {"tool_call": call}, execute)]
                        self.assertEqual(len(result), 2)
                        self.assertEqual(result[0].content, result[1].content)
                        if state == "ready":
                            self.assertEqual(result[1].content, ["reviewed"])
                            evaluator.assert_called_once()
                        elif mode == "best_effort":
                            self.assertEqual(result[1].content, ["native"])
                        else:
                            self.assertIn("withheld", result[1].content[0]["text"])
                        if state == "pending" and mode == "best_effort":
                            owner.scope.ensure.assert_not_awaited()
                        else:
                            owner.scope.ensure.assert_awaited_once()
                        if state != "ready":
                            owner.scope.register.assert_not_awaited()

    async def test_stream_delivery_does_not_extend_the_final_failure_action(self) -> None:
        with native_modules(), patch.dict(sys.modules, {
            "agentscope._utils._common": SimpleNamespace(_json_loads_with_repair=json.loads),
            "aw_sdk_qwenpaw._native.aw_scope": SimpleNamespace(Scope=Mock()),
        }):
            sys.modules["agentscope.tool"]._toolkit = Mock()
            native = importlib.import_module("aw_sdk_qwenpaw._native.after_resident")
            hooks = [
                {"event": "tool.after", "step_tools": ["read"], "assurance": "best_effort", "on_error": "report"},
                {"event": "tool.after", "step_tools": ["write"], "on_error": "withhold_result",
                 "replace_result": True, "delivery_tools": ["read", "write"]},
            ]
            owner = native.DeferredResident({"deferred_plugin": Mock(), "hooks": hooks}, Mock(), None)
            read = SimpleNamespace(name="read")
            self.assertTrue(owner.withhold(read, streaming=True))
            self.assertFalse(owner.withhold(read))
            self.assertTrue(owner.withhold(SimpleNamespace(name="write")))
            self.assertFalse(owner.withhold(SimpleNamespace(name="other"), streaming=True))

    async def test_public_attachment_preserves_text_when_tools_cannot_be_checked(self):
        with native_modules():
            native = importlib.import_module("aw_sdk_qwenpaw._native.sdk")
            instance = SimpleNamespace(
                capabilities={"events": {"tool.after": ["replace_result"]}},
                task=AsyncMock(side_effect=RuntimeError("private fixture error")),
            )
            middleware = native.QwenPawMiddleware(instance, set())
            agent = SimpleNamespace(state=SimpleNamespace(session_id="test"))
            call = SimpleNamespace(id="call", name="tool")

            async def execute(**kwargs):
                self.fail("unverified tool ran")
                yield

            async def reply():
                async for item in middleware.on_acting(agent, {"tool_call": call}, execute):
                    yield item
                yield "native reply"

            with self.assertLogs(level="WARNING") as logs:
                denied, final = [item async for item in middleware.on_reply(agent, {}, reply)]
            self.assertNotIn("private fixture error", str(logs.output))
            self.assertEqual(denied.values["state"], "denied")
            self.assertEqual(final, "native reply")
            self.assertFalse(middleware.busy)

    async def test_public_middleware_rejects_unprotected_stream_installation(self):
        with native_modules():
            native = importlib.import_module("aw_sdk_qwenpaw._native.sdk")
            plugin = native.QwenPawPlugin(Mock())
            with self.assertRaisesRegex(native.AwError, "result_protection_requires_resident"):
                plugin.ready({"hooks": [{
                    "event": "tool.after", "step": "replace", "on_error": "report",
                    "budget_ms": 1000, "replace_result": True,
                }]})

    async def test_only_matching_phases_serialize_and_failed_checks_stay_local(self):
        with native_modules():
            native = importlib.import_module("aw_sdk_qwenpaw._native.sdk")
            hooks = [
                {"event": "tool.before", "step": "check", "step_tools": ["guarded"], "on_error": "block"},
                {"event": "tool.after", "step": "observe", "step_tools": ["observed"], "on_error": "report"},
            ]
            task = Mock(fallback=False, routes={"hooks": hooks}, invoke_native=AsyncMock())
            acting = native.Acting(task)
            agent = SimpleNamespace(state=SimpleNamespace(session_id="session"))
            executed = []
            result = Response(state="success")
            result.model_dump = Mock(side_effect=ValueError("private output"))

            async def execute(tool_call):
                executed.append(tool_call.name)
                yield result

            async def run(call):
                return [item async for item in acting.run(agent, {"tool_call": call}, execute)]

            call = Response(id="one", name="guarded")
            call.model_dump = Mock(side_effect=ValueError("private input"))
            with self.assertLogs(level="WARNING") as logs:
                denied, = await run(call)
                self.assertEqual(denied.values["state"], "denied")
                other = Response(id="two", name="unrelated")
                other.model_dump = Mock(side_effect=AssertionError("unexpected serialization"))
                self.assertEqual(await run(other), [result])
                other.model_dump.assert_not_called()
                result.model_dump.assert_not_called()
                observed = Response(id="three", name="observed")
                observed.model_dump = Mock(wraps=observed.model_dump)
                self.assertEqual(await run(observed), [result])
                observed.model_dump.assert_called_once_with(mode="json")
                result.model_dump.assert_called_once_with(mode="json")
            self.assertEqual(executed, ["unrelated", "observed"])
            self.assertNotIn("private", str(logs.output))
            task.invoke_native.assert_not_awaited()

    async def test_interrupted_hook_chain_drains_the_open_event(self):
        with native_modules():
            native = importlib.import_module("aw_sdk_qwenpaw._native.sdk")
            hooks = [{"event": "tool.after", "step": step} for step in ("outer", "inner")]
            task = Mock(fallback=False, routes={"hooks": hooks}, abort_event=AsyncMock())
            acting = native.Acting(task)
            agent = SimpleNamespace(state=SimpleNamespace(session_id="session"))
            call = Response(id="one", name="tool")
            result = Response(state="success")
            replacement = Mock(model_dump=Mock(side_effect=ValueError("private result")))
            task.invoke_native = AsyncMock(return_value=(0, b'{"aw_replacement": {}}', b""))
            with patch.object(Response, "model_validate", return_value=replacement):
                with self.assertLogs(level="WARNING"):
                    self.assertIs(await acting.evaluate(agent, call, result), result)
            task.invoke_native.assert_awaited_once()
            task.abort_event.assert_awaited_once_with(hooks[1], task.invoke_native.await_args.args[1])
            self.assertEqual(task.abort_event.await_args.args[1]["tool_response"], result.model_dump())
            task.abort_event.reset_mock()
            task.invoke_native.side_effect = OSError("already drained by SDK")
            with self.assertLogs(level="WARNING"):
                self.assertIs(await acting.evaluate(agent, call, result), result)
            task.abort_event.assert_not_awaited()

    async def test_native_failure_and_cancellation_propagate(self):
        with native_modules():
            native = importlib.import_module("aw_sdk_qwenpaw._native.sdk")
            task = Mock(fallback=False, routes={"hooks": [{"event": "tool.after", "step": "$aw.observe"}]})
            acting = native.Acting(task)
            agent = SimpleNamespace(state=SimpleNamespace(session_id="session"))
            call = Response(id="one", name="tool")
            for error in (ValueError("native failure"), asyncio.CancelledError()):
                async def execute(**kwargs):
                    raise error
                    yield

                with self.assertRaises(type(error)) as raised:
                    [item async for item in acting.run(agent, {"tool_call": call}, execute)]
                self.assertIs(raised.exception, error)

    async def test_before_order_and_after_unwind_preserve_replacement_chain(self) -> None:
        with native_modules():
            native = importlib.import_module("aw_sdk_qwenpaw._native.sdk")
            calls = []
            hooks = [
                {"event": event, "step": step, "on_error": "report"}
                for event in ("tool.before", "tool.after")
                for step in ("outer", "inner")
            ]

            original_hooks = deepcopy(hooks)

            async def invoke(hook: dict, payload: dict) -> tuple[int, bytes, bytes]:
                calls.append((hook["event"], hook["step"], deepcopy(payload)))
                if hook["event"] == "tool.before":
                    return 0, b"", b""
                text = payload["tool_response"]["content"][0]["text"]
                value = "redacted" if hook["step"] == "inner" else "wrapped:" + text
                return (
                    0,
                    json.dumps(
                        {"aw_replacement": {"state": "success", "content": [{"text": value}]}}
                    ).encode(),
                    b"",
                )

            task = SimpleNamespace(fallback=False, routes={"hooks": hooks}, invoke_native=invoke)
            acting = native.Acting(task)
            original = Response(state="success", content=[{"text": "sensitive"}])
            chunk = object()
            executions = []

            async def execute(**_: object):
                executions.append("native")
                yield chunk
                yield original

            agent = SimpleNamespace(state=SimpleNamespace(session_id="session"))
            call = Response(id="call", name="custom", input="{}")
            output = [item async for item in acting.run(agent, {"tool_call": call}, execute)]
            self.assertEqual(executions, ["native"])
            self.assertEqual(
                [(event, step) for event, step, _ in calls],
                [
                    ("tool.before", "outer"),
                    ("tool.before", "inner"),
                    ("tool.after", "inner"),
                    ("tool.after", "outer"),
                ],
            )
            self.assertEqual(calls[-1][2]["tool_response"]["content"], [{"text": "redacted"}])
            self.assertIs(output[0], chunk)
            self.assertEqual(output[1].model_dump()["content"], [{"text": "wrapped:redacted"}])
            self.assertEqual(original.model_dump()["content"], [{"text": "sensitive"}])
            self.assertEqual(task.routes["hooks"], original_hooks)

    async def test_unmatched_shadow_does_not_open_approval_event(self):
        def module(name, **values):
            result = ModuleType(name)
            result.__dict__.update(values)
            return result

        with native_modules():
            sys.modules["agentscope.message"].ToolCallBlock = type("ToolCallBlock", (), {})
            sys.modules["agentscope.message"].ToolResultState = SimpleNamespace(
                DENIED="denied", ERROR="error", INTERRUPTED="interrupted"
            )
            sys.modules["agentscope.tool"].ToolBase = type("ToolBase", (), {})
            sys.modules["agentscope.tool"].Toolkit = type("Toolkit", (), {})
            modules = {
                "agentscope.agent": module("agentscope.agent", Agent=type("Agent", (), {})),
                "agentscope.model": module(
                    "agentscope.model", ChatResponse=Response, OpenAIChatModel=type("Model", (), {})
                ),
                "agentscope.tool._toolkit": module(
                    "agentscope.tool._toolkit", _json_loads_with_repair=json.loads
                ),
                "qwenpaw": module("qwenpaw"),
                "qwenpaw.agents": module("qwenpaw.agents"),
                "qwenpaw.agents.react_agent": module(
                    "qwenpaw.agents.react_agent", QwenPawAgent=type("QwenPawAgent", (), {})
                ),
                "qwenpaw.drivers": module("qwenpaw.drivers"),
                "qwenpaw.drivers.adapters": module("qwenpaw.drivers.adapters"),
                "qwenpaw.drivers.adapters.agentscope_tool": module(
                    "qwenpaw.drivers.adapters.agentscope_tool",
                    DriverCapabilityTool=type("DriverCapabilityTool", (), {}),
                ),
                "qwenpaw.tool_calls": module(
                    "qwenpaw.tool_calls", ToolCoordinatorMiddleware=type("Coordinator", (), {})
                ),
                "aw_sdk_qwenpaw._driver_approval": module(
                    "aw_sdk_qwenpaw._driver_approval", actor=Mock(), current=ContextVar("current")
                ),
                "aw_sdk_qwenpaw._native.plugin": module(
                    "aw_sdk_qwenpaw._native.plugin", enforces_tool=Mock(return_value=False),
                    tool_event=Mock(return_value=[]),
                ),
                "aw_sdk_qwenpaw._native.sdk": module(
                    "aw_sdk_qwenpaw._native.sdk", close_plugin=Mock(), unavailable_tool=Mock()
                ),
            }
            with patch.dict(sys.modules, modules):
                native = importlib.import_module("aw_sdk_qwenpaw._approvals")
                task = SimpleNamespace(
                    closed=False,
                    fallback=False,
                    routes={"hooks": [{
                        "event": "tool.before", "step": "shadow", "event_tools": ["record"],
                        "step_tools": ["record"], "on_error": "report",
                        "shadow": {"only": True, "event_tools": ["record"], "step_tools": ["record"]},
                    }]},
                )
                middleware = native.Middleware(SimpleNamespace(instance=Mock(), tool_cwd=Mock()))
                middleware.admission = SimpleNamespace(task=task, prepare_attached=AsyncMock())
                middleware.evaluate = AsyncMock(return_value=True)
                middleware.calls = {}
                agent = SimpleNamespace(state=SimpleNamespace(session_id="session"))
                call = Response(id="call", name="other", input="{}")

                async def execute(**_):
                    yield "native"

                result = [item async for item in middleware.on_acting(agent, {"tool_call": call}, execute)]
                self.assertEqual(result, ["native"])
                middleware.evaluate.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
