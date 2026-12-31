"""Native parsing, Hook policies, bounded cleanup and private streaming regressions."""

import errno

from native_resident_support import *
from agentscope.tool import FunctionTool, Toolkit, _toolkit
from agentscope._utils._common import _json_loads_with_repair
from aw_resident_test import aw_resident


class ReviewResidentTests(NativeFixture):
    def test_shared_tool_selectors(self):
        cases = ROOT / "tests/fixtures/tool-selectors.json"
        for case in json.loads(cases.read_text().replace("ADAPTER", "qwenpaw")):
            self.assertEqual(PLUGIN.selects_tool(case, case["name"]), case["selected"], case)

    async def test_required_first_tool_attaches_within_the_startup_window(self):
        from unittest.mock import AsyncMock, Mock
        with patch.object(sys, "path", [str(ROOT / "sdk/python/src"), *sys.path]):
            from aw_resident_test.after_resident import DeferredResident
            from aw_resident_test.deferred import DeferredPlugin

        hook = {"event": "tool.before", "step": "check", "on_error": "block", "budget_ms": 1000}
        plugin = DeferredPlugin(endpoint="/unused", availability="required", attach_timeout_ms=1000,
                                tool_policy={"tool.before": {"enforce": ["*"]}})
        task = Mock(routes={"hooks": [hook], "policy_revision": "revision"},
                    binding={"instance_id": "fixture"}, invoke_native=AsyncMock(return_value=(0, b"", b"")),
                    watch_scope=AsyncMock(return_value=Mock(validate=AsyncMock())),
                    call=AsyncMock(return_value={"invocations_per_binding": 1}), close_attachment=AsyncMock())
        plugin.instance.task = AsyncMock(return_value=task)
        mw = DeferredResident({"hooks": [], "deferred_plugin": plugin}, PLUGIN.AwToolMiddleware, None)
        async def tool(call):
            task.invoke_native.assert_awaited_once()
            yield response()
        mw, agent, coordinator = self.setup_agent(tool, middleware=mw)
        try:
            async def reply():
                self.assertNotEqual(plugin.instance.state, "ready")
                asyncio.get_running_loop().call_later(0.03, setattr, plugin.instance, "state", "ready")
                async for item in Agent._acting(agent, self.call()):
                    yield item
            result = [item async for item in mw.on_reply(agent, {}, reply)]
            self.assertEqual(result[-1].content[0].text, "native result")
            self.assertFalse(plugin.instance.wait_for_attach)
            task.invoke_native.assert_awaited_once()
        finally:
            await coordinator.shutdown()

    async def test_attachment_faults_stay_local_and_preserve_later_replies(self):
        from unittest.mock import AsyncMock, Mock
        with patch.object(sys, "path", [str(ROOT / "sdk/python/src"), *sys.path]):
            from aw_resident_test import after_resident

        for stage in (
            "register_invocation", "finish_invocation", "callback", "malformed", "capacity",
            "strict", "unselected", "shadow", "shadow_capacity", "enable_invocations",
        ):
            with self.subTest(fault=stage):
                fault = stage
                executed = []

                async def run(value: int):
                    executed.append(value)
                    return ToolChunk(content=[TextBlock(text="fixture body")])

                toolkit = Toolkit(tools=[FunctionTool(run, name="tool")])

                async def tool(call):
                    async for item in toolkit.call_tool(call, agent.state):
                        yield item

                async def rpc(command):
                    if command["method"] == fault:
                        raise RuntimeError("private fixture error")
                    return {"invocations_per_binding": 0 if fault in ("capacity", "unselected", "shadow_capacity") else 8}

                async def invoke(hook, payload):
                    if fault == "shadow":
                        return 0, b'{"aw_withheld":true}', b""
                    if fault == "callback":
                        raise RuntimeError("private fixture error")
                    return 0, b"invalid" if fault == "malformed" else b"", b""

                hook = {"event": "tool.after", "step": "replace", "replace_result": True,
                        "on_error": "withhold_result" if fault == "strict" else "report",
                        "step_tools": ["tool"], "budget_ms": 1000}
                if fault in ("unselected", "enable_invocations"):
                    hook["step_tools"] = ["other"]
                if fault.startswith("shadow"):
                    hook["shadow"] = {"only": True, "step_tools": ["tool"]}
                watch = Mock(validate=AsyncMock(), policy_revision="revision")
                task = Mock(routes={"hooks": [hook], "policy_revision": "revision"},
                            binding={"instance_id": "fixture"}, call=rpc, invoke_native=invoke,
                            watch_scope=AsyncMock(return_value=watch))
                admission = Mock(task=task, prepare_attached=AsyncMock(), close=AsyncMock())
                plugin = Mock(input_enabled=False, attach_timeout_ms=1000, tool_policy=None)
                plugin.instance.capabilities = {"events": {"tool.after": ["replace_result"]}}
                mw = after_resident.DeferredResident(
                    {"deferred_plugin": plugin, "hooks": []}, PLUGIN.AwToolMiddleware, None
                )
                mw, agent, coordinator = self.setup_agent(tool, middleware=mw, toolkit=toolkit)
                try:
                    with patch.object(after_resident, "Admission", return_value=admission), patch.object(
                        aw_resident, "cleanup_failed", True
                    ):
                        value = "x" * 1048576 if fault == "strict" else 1
                        result = await self.request(mw, agent, [self.call(value=value)])
                        self.assertNotIn("private fixture error", str(result))
                        if fault == "unselected":
                            watch.validate.assert_not_awaited()
                        if fault == "capacity":
                            chunk, terminal = result
                            self.assertIsInstance(chunk, ToolChunk)
                            self.assertTrue(chunk.is_last)
                            self.assertIsInstance(terminal, ToolResponse)
                            self.assertEqual(chunk.content, terminal.content)
                        if fault in ("unselected", "shadow", "shadow_capacity", "enable_invocations"):
                            self.assertIn("fixture body", str(result))
                            self.assertEqual(mw.sequence, int(fault == "shadow"))
                        if fault in ("register_invocation", "callback", "malformed", "capacity", "strict"):
                            self.assertNotIn("fixture body", str(result))
                            self.assertNotEqual(result[-1].state.value, "success")
                        self.assertEqual(executed, [] if fault in ("capacity", "strict") else [1])
                        self.assertTrue(mw.request_released)
                        self.assertFalse(mw.failed)
                        fault = "healthy"
                        later = await self.request(mw, agent, [self.call("later", value=2)])
                        self.assertEqual(later[-1].state.value, "success")
                        self.assertEqual(executed[-1], 2)
                finally:
                    await coordinator.shutdown()

    async def test_large_input_cannot_bypass_strict_result_policy(self):
        executed = []
        async def tool(call):
            executed.append(call.id)
            yield response()
        hook = {"event": "tool.after", "step": "strict", "on_error": "withhold_result",
                "budget_ms": 1000, "step_tools": ["tool"]}
        mw, agent, coordinator = self.setup_agent(tool, hooks=[hook])
        try:
            with self.assertRaises(ResidentFailure):
                await self.request(mw, agent, [self.call(value="a" * 1048576), self.call("next")])
            self.assertTrue(mw.failed)
            self.assertEqual(executed, [])
            self.assertFalse(mw.active)
            aw_resident.check_cleanup()
        finally:
            await coordinator.shutdown()

    async def test_large_input_is_local_to_one_tool_and_preserves_registration_order(self):
        for policy in ("unrelated", "replace", "before"):
            with self.subTest(policy=policy):
                executed = []
                async def tool(call):
                    executed.append(call.id)
                    yield response("native result")
                hook = {"event": "tool.before" if policy == "before" else "tool.after",
                        "step": "check", "on_error": "report", "budget_ms": 1000,
                        "replace_result": policy == "replace",
                        "step_tools": ["other" if policy == "unrelated" else "tool"]}
                mw, agent, coordinator = self.setup_agent(tool, hooks=[hook])
                try:
                    items = await self.request(mw, agent, [self.call(value="a" * 1048576), self.call("next")])
                    self.assertEqual(executed, ["next"] if policy == "before" else ["native", "next"])
                    self.assertEqual(mw.sequence, 1)
                    self.assertFalse(mw.failed)
                    self.assertFalse(mw.active)
                    self.assertEqual(items[-1].state.value, "success")
                    if policy == "replace":
                        self.assertEqual(items[1].state.value, "error")
                        self.assertNotIn("native result", str(items[:2]))
                    elif policy == "before":
                        self.assertNotEqual(items[0].state.value, "success")
                    else:
                        self.assertEqual(items[0].content[0].text, "native result")
                finally:
                    await coordinator.shutdown()

    async def test_incomplete_native_assembly_rejects_before_model_or_tool(self):
        for name in ("_aw_managed_acting_impl", "_aw_managed_parser",
                     "_aw_managed_toolkit", "_aw_managed_toolkit_call"):
            with self.subTest(missing=name):
                entered = []
                async def tool(tool_call):
                    entered.append("tool")
                    yield response()
                middleware, agent, _ = self.setup_agent(tool)
                delattr(agent, name)
                async def reply():
                    entered.append("model")
                    async for item in Agent._acting(agent, self.call()):
                        yield item
                with self.assertRaisesRegex(ResidentFailure, "assembly is incomplete"):
                    [item async for item in middleware.on_reply(agent, {}, reply)]
                self.assertEqual(entered, [])
                self.assertTrue(middleware.failed)
                self.assertTrue(middleware.scope.closed)
                self.assertEqual(middleware.active, {})

    async def toolkit_agent(self, schema, *, hooks=None, coordinator=None):
        seen = []
        async def function(**kwargs):
            seen.append(kwargs)
            return ToolChunk(content=[TextBlock(text="result")])
        function_tool = FunctionTool(function, name="tool", input_schema=schema)
        toolkit = Toolkit(tools=[function_tool])
        async def dispatch(tool_call):
            async for item in toolkit.call_tool(tool_call, agent.state):
                yield item
        mw, agent, coordinator = self.setup_agent(dispatch, hooks=hooks, coordinator=coordinator, toolkit=toolkit)
        return mw, agent, coordinator, seen, function_tool

    async def test_native_repair_registers_the_effective_tool_arguments(self):
        cases = [("", {}, {}), (" \n\t", {}, {}),
                 ('{"value": "42"}', {"value": {"type": "integer"}}, {"value": 42}),
                 ("{value: 42}", {"value": {"type": "integer"}}, {"value": 42})]
        for raw, properties, expected in cases:
            with self.subTest(raw=raw):
                mw, agent, _, seen, _ = await self.toolkit_agent({"type": "object", "properties": properties})
                registered = []
                original = mw.scope.register
                async def register(sequence, identity, name, arguments):
                    registered.append(arguments)
                    await original(sequence, identity, name, arguments)
                mw.scope.register = register
                await self.request(mw, agent, [ToolCallBlock(id="native", name="tool", input=raw)])
                self.assertEqual(registered, [expected])
                self.assertEqual(seen, [expected])
                self.assertTrue(mw.scope.closed)

    async def test_native_reparse_cannot_change_registered_argument_types(self):
        loop = asyncio.get_running_loop()
        errors = []
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _, context: errors.append(context))
        try:
            for mutation in ("schema", "toolkit", "call_tool", "parser"):
                with self.subTest(mutation=mutation):
                    hooks = [{"event": "tool.before", "step": "check", "on_error": "block", "budget_ms": 1000}]
                    schema = {"type": "object", "properties": {"value": {"type": "integer"}}}
                    mw, agent, _, seen, tool = await self.toolkit_agent(schema, hooks=hooks)
                    async def invoke(hook, payload):
                        tool.input_schema["properties"]["value"] = {"type": "string"}
                        if mutation == "toolkit":
                            agent.toolkit = Toolkit(tools=[tool])
                        elif mutation == "call_tool":
                            agent.toolkit.call_tool = MethodType(Toolkit.call_tool, agent.toolkit)
                        elif mutation == "parser":
                            _toolkit._json_loads_with_repair = _json_loads_with_repair
                        return 0, b""
                    mw.scope.invoke = invoke
                    parser = _toolkit._json_loads_with_repair
                    try:
                        if mutation == "schema":
                            _, rejected = await self.request(mw, agent, [self.call()])
                            self.assertEqual(rejected.state.value, "error")
                        else:
                            with self.assertRaises(ResidentFailure):
                                await self.request(mw, agent, [self.call()])
                    finally:
                        _toolkit._json_loads_with_repair = parser
                    self.assertEqual(seen, [])
                    self.assertEqual(mw.failed, mutation != "schema")
                    self.assertTrue(mw.scope.closed)
        finally:
            try:
                await asyncio.wait_for(loop.shutdown_asyncgens(), 1)
                await asyncio.sleep(0)
                self.assertEqual(errors, [])
            finally:
                loop.set_exception_handler(previous)

    async def test_nested_native_toolkit_keeps_its_own_arguments(self):
        for shared in (False, True):
            with self.subTest(shared_toolkit_and_native_id=shared):
                inner_calls, outer_calls = [], []
                async def inner(value):
                    inner_calls.append(value)
                    return ToolChunk(content=[TextBlock(text="inner")])
                inner_tool = FunctionTool(inner, name="inner")
                inner_toolkit = Toolkit(tools=[inner_tool])
                async def outer(value):
                    outer_calls.append(value)
                    inner_call = ToolCallBlock(id="native" if shared else "inner", name="inner", input='{"value": 2}')
                    async for _ in inner_toolkit.call_tool(inner_call, agent.state):
                        pass
                    return ToolChunk(content=[TextBlock(text="outer")])
                toolkit = Toolkit(tools=[FunctionTool(outer, name="tool"), inner_tool])
                if shared:
                    inner_toolkit = toolkit
                async def dispatch(tool_call):
                    async for item in toolkit.call_tool(tool_call, agent.state):
                        yield item
                mw, agent, _ = self.setup_agent(dispatch, toolkit=toolkit)
                result = await self.request(mw, agent, [self.call(value=1)])
                self.assertEqual(outer_calls, [1])
                self.assertEqual(inner_calls, [2])
                self.assertEqual(result[0].content[0].text, "outer")
                self.assertEqual(mw.sequence, 1)
                self.assertFalse(mw.failed)
                self.assertTrue(mw.scope.closed)

    async def test_typed_scope_transport_failures_follow_hook_policy(self):
        payload = {"tool_call": {"name": "tool"}}
        for event, action in [("tool.before", "report"), ("tool.before", "block"),
                              ("tool.after", "report"), ("tool.after", "withhold_result")]:
            with self.subTest(event=event, action=action):
                hook = {"event": event, "step": "check", "on_error": action, "budget_ms": 1000}
                middleware = PLUGIN.AwToolMiddleware({}, hook)
                async def invoke(*_):
                    raise SCOPE.ScopeTransportFailure("fixed size failure")
                middleware.scope = SimpleNamespace(invoke_native=invoke)
                if action == "withhold_result":
                    with self.assertRaises(PLUGIN.CallbackFailure):
                        await middleware._run(payload)
                elif action == "block":
                    self.assertEqual((await middleware._run(payload)).state.value, "denied")
                else:
                    self.assertIsNone(await middleware._run(payload))
                async def unavailable(*_):
                    raise RuntimeError("scope closed")
                middleware.scope.invoke_native = unavailable
                with self.assertRaisesRegex(RuntimeError, "scope closed"):
                    await middleware._run(payload)
        with self.assertRaises(SCOPE.ScopeTransportFailure):
            await SCOPE.command({}, "invoke", {"input": "x" * 1024 * 1024}, 1)

    async def test_real_scope_response_limit_uses_typed_transport_failure(self):
        with tempfile.TemporaryDirectory(prefix="scope-output-", dir=OUTPUT) as root:
            executable = Path(root) / "oversized"
            executable.write_text("#!" + sys.executable + "\nimport sys\nsys.stdout.write('x' * (1024 * 1024 + 1))\n")
            executable.chmod(0o700)
            with self.assertRaises(SCOPE.ScopeTransportFailure):
                await asyncio.wait_for(SCOPE.command({"executable": str(executable), "binding": "unused"}, "invoke", {}, 1), 2)

    async def test_native_permission_denial_is_local_to_one_call(self):
        entered, completed = [], []

        async def before(arguments, ctx):
            if ctx.tool_call_id == "blocked":
                raise PermissionError("private denial detail")

        async def tool(call):
            entered.append(call.id)
            yield response()

        async def after(result, ctx):
            completed.append(ctx.tool_call_id)

        hook = {"event": "tool.after", "step": "observe", "on_error": "report", "budget_ms": 1000}
        mw, agent, coordinator = self.setup_agent(tool, hooks=[hook])
        coordinator.hooks.register("tool", before=before, after=after)
        try:
            with self.assertLogs("qwenpaw.tool_calls._coordinator", level="WARNING") as logs:
                chunk, denied, allowed = await self.request(mw, agent, [self.call("blocked"), self.call("next")])
            self.assertEqual(entered, ["next"])
            self.assertEqual(completed, ["next"])
            self.assertTrue(chunk.is_last)
            for item in (chunk, denied):
                self.assertEqual(item.id, "blocked")
                self.assertEqual(item.state.value, "error")
                self.assertEqual(item.content[0].text, "The native Hook denied permission to run the tool.")
            self.assertEqual(allowed.content[0].text, "native result")
            self.assertEqual([p["tool_call"]["id"] for _, p in mw.scope.callbacks], ["blocked", "next"])
            self.assertNotIn("private denial detail", str((logs.output, mw.scope.callbacks)))
            self.assertFalse(mw.failed)
            self.assertFalse(mw.active)
            self.assertTrue(mw.scope.closed)
        finally:
            await coordinator.shutdown()

    async def test_native_user_hook_failure_poisoning_preserves_cleanup(self):
        for phase, error in (
            ("before", ValueError("private hook detail")),
            ("after", ValueError("private hook detail")),
            ("before", PermissionError(errno.EACCES, "private hook detail")),
            ("after", PermissionError("private hook detail")),
        ):
            with self.subTest(phase=phase, error=type(error).__name__):
                seen = []
                async def tool(tool_call):
                    seen.append(True)
                    yield response()
                async def broken(*args):
                    raise error
                coordinator = ToolCoordinator()
                coordinator.hooks.register("tool", **{phase: broken})
                mw, agent, _ = self.setup_agent(tool, coordinator=coordinator)
                with self.assertLogs("aw_resident_test.aw_native", level="ERROR") as logs:
                    with self.assertRaises(ResidentFailure):
                        await self.request(mw, agent, [self.call()])
                self.assertIn(f"stage={phase}_call", logs.output[0])
                self.assertIn(type(error).__name__, logs.output[0])
                self.assertNotIn("private hook detail", str(logs.output))
                self.assertFalse(aw_resident.cleanup_failed)
                self.assertEqual(bool(seen), phase == "after")
                self.assertTrue(mw.failed)
                self.assertTrue(mw.scope.closed)

    async def test_cleanup_timeout_fences_worker_and_retains_original_task(self):
        entered, cancelled, release = [asyncio.Event() for _ in range(3)]
        async def resistant():
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            raise ValueError("late private cleanup failure")
        task = asyncio.create_task(resistant())
        await entered.wait()
        async def tool(tool_call):
            yield response()
        existing, agent, _ = self.setup_agent(tool)
        existing.agent = agent
        existing.scope.environment = {}
        with patch.object(aw_resident, "cleanup_failed", False):
            try:
                with patch.object(aw_resident, "CLEANUP_TIMEOUT", 0.02), patch.object(aw_resident, "CANCEL_TIMEOUT", 0.02):
                    with self.assertRaisesRegex(ResidentFailure, "restart required"):
                        await asyncio.wait_for(aw_resident.settle(task), 0.5)
                await asyncio.wait_for(cancelled.wait(), timeout=1)
                self.assertIn(task, aw_resident.pending_cleanup)
                self.assertFalse(task.done())
                with self.assertRaisesRegex(ResidentFailure, "restart required"):
                    existing.check()
                new, new_agent, _ = self.setup_agent(tool)
                with self.assertRaisesRegex(ResidentFailure, "restart required"):
                    await self.request(new, new_agent, [self.call()])
                self.assertFalse(new.opened)
                self.assertIsNone(new.lease_context)
                self.assertIsNone(new.scope.environment)
            finally:
                release.set()
                await asyncio.wait({task}, timeout=1)
                await asyncio.sleep(0)
                self.assertTrue(task.done())
                self.assertNotIn(task, aw_resident.pending_cleanup)
                self.assertFalse(task._log_traceback, "late exception was not retrieved")
                self.assertTrue(aw_resident.cleanup_failed)

    async def test_unselected_strict_post_keeps_public_native_streaming(self):
        for field in ("event_tools", "step_tools"):
            with self.subTest(selector=field):
                async def tool(tool_call):
                    yield ToolChunk(content=[TextBlock(text="chunk")], is_last=False)
                    yield response()
                hooks = [{"event": "tool.after", "step": "strict", "on_error": "withhold_result",
                          "budget_ms": 1000, field: ["native:qwenpaw:another"]}]
                mw, agent, _ = self.setup_agent(tool, hooks=hooks)
                output = await self.request(mw, agent, [self.call()])
                self.assertTrue(any(isinstance(item, ToolChunk) for item in output))
                self.assertEqual(len(mw.scope.callbacks), 1)

    async def test_private_report_mode_holds_split_secret_from_all_native_streams(self):
        entered, release = asyncio.Event(), asyncio.Event()
        after = []
        @asynccontextmanager
        async def private():
            yield PrivateExecution({}, {}, lambda value: json.loads(json.dumps(value).replace("split-secret", "[redacted]")), {"KEY": "split-secret"})
        async def tool(tool_call):
            entered.set()
            await release.wait()
            yield ToolChunk(content=[TextBlock(id="same", text="split-")], is_last=False)
            yield ToolChunk(content=[TextBlock(id="same", text="secret")], is_last=False)
            yield response("split-secret")
        async def native_after(result, context):
            after.append(result.model_dump(mode="json"))
        coordinator = ToolCoordinator()
        coordinator.hooks.register("tool", after=native_after)
        hooks = [{"event": "tool.after", "step": "observe", "on_error": "report", "budget_ms": 1000}]
        mw, agent, _ = self.setup_agent(tool, hooks=hooks, coordinator=coordinator,
                                        context=SimpleNamespace(aw_execution_factory=private, aw_environment_version=1))
        task = asyncio.create_task(self.request(mw, agent, [self.call()]))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            entry = coordinator.get("native")
            subscriber = asyncio.Queue()
            entry.stream.add_subscriber(subscriber)
            release.set()
            results = await asyncio.wait_for(task, 2)
            self.assertEqual(len(results), 2)
            self.assertIsInstance(results[0], ToolChunk)
            self.assertIsInstance(results[1], ToolResponse)
            self.assertEqual([item.content[0].text for item in results], ["[redacted]", "[redacted]"])
            self.assertNotIn("split-secret", json.dumps(after))
            self.assertNotIn("split-secret", json.dumps(mw.scope.callbacks))
            while not subscriber.empty():
                self.assertNotIsInstance(subscriber.get_nowait(), ToolChunk)
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
            await coordinator.shutdown()
