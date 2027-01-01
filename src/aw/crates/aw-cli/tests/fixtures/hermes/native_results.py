"""Exercise strict history delivery and approval with the pinned Hermes executor."""

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from native_support import NativeFixture


class ResultTests(NativeFixture):
    def setUp(self):
        super().setUp()
        sdk = self.plugin_path.parents[3] / "sdk/python/src"
        self.enterContext(patch.object(sys, "path", [str(sdk), *sys.path]))

    def sdk(self, hook):
        from aw_hermes_plugin import aw_gateway
        from aw_hermes_plugin.aw_sdk_attach import SdkBinding

        manager = self.manager()
        ctx = self.context(manager)
        ctx._manager = manager
        ctx.register_rpc = Mock()
        ctx.on_unload = self.addCleanup
        ctx.session_cwd = lambda: str(Path.cwd())
        self.plugin.register(ctx)

        def invoke(hook, payload):
            reply = subprocess.run(
                [self.command, "hook", "--step", hook["step"]], input=json.dumps(payload).encode(),
                capture_output=True, timeout=3, check=False)
            return reply.returncode, reply.stdout, reply.stderr

        owner = SimpleNamespace(ctx=ctx, call=lambda fn, *args, timeout: fn(*args))
        task = SimpleNamespace(routes={"hooks": [hook]}, cwd=ctx.session_cwd(), invoke_native=invoke,
                               _active_scope=lambda: True)
        binding = SdkBinding(owner, task, "session")
        self.enterContext(patch.object(aw_gateway, "_attachment", owner))
        self.enterContext(patch.object(aw_gateway, "_bound", return_value=binding))
        aw_gateway._install_guards(None)
        return manager

    def test_sdk_metadata_does_not_pin_arguments_or_block_native_rewrites(self):
        from aw_hermes_plugin import aw_gateway
        from hermes_cli import plugins

        manager = self.sdk({"event": "tool.before", "step": "$aw.observe", "on_error": "report",
                            "budget_ms": 1000})
        binding = aw_gateway._bound.return_value
        binding.task.invoke_native = Mock(side_effect=OSError("private fixture"))
        manager._hooks["pre_tool_call"].append(lambda **kw: {"action": "modify", "args": {"path": "new"}})
        with patch("hermes_cli.lifecycle.invoke_hook", manager.invoke_hook):
            result = plugins._dispatch_pre_tool_call_hooks(
                "read_file", {"path": "old"}, session_id="session", api_request_id="request", tool_call_id="call")
        self.assertEqual(result, (None, {"path": "new"}))
        binding.task.invoke_native.assert_called_once()

    def test_sdk_shadow_keeps_native_rewrites_and_skips_unrelated_tools(self):
        from aw_hermes_plugin import aw_gateway
        from hermes_cli import plugins

        manager = self.sdk({"event": "tool.before", "step": "guard", "on_error": "block",
                            "budget_ms": 1000, "step_tools": ["terminal"],
                            "shadow": {"step_tools": ["native:hermes:read_file"], "only": False}})
        binding = aw_gateway._bound.return_value
        binding.task.invoke_native = Mock(return_value=(2, b"{}", b""))
        manager._hooks["pre_tool_call"].append(lambda **kw: {"action": "modify", "args": {"path": "new"}})
        with patch("hermes_cli.lifecycle.invoke_hook", manager.invoke_hook):
            for name in ("read_file", "write_file"):
                result = plugins._dispatch_pre_tool_call_hooks(
                    name, {"path": "old"}, session_id="session", api_request_id="request", tool_call_id=name)
                self.assertEqual(result, (None, {"path": "new"}))
        binding.task.invoke_native.assert_called_once()
        self.assertEqual(binding.task.invoke_native.call_args.args[1]["tool_name"], "read_file")

    def test_sdk_preserves_native_dispatch_errors_and_sanitizes_attachment_failures(self):
        from aw_hermes_plugin import aw_gateway
        from hermes_cli import plugins

        native = Mock(side_effect=RuntimeError("native failure"))
        self.enterContext(patch.object(plugins, "_dispatch_pre_tool_call_hooks", native))
        self.sdk({"event": "tool.after", "step": "redact", "on_error": "report", "replace_result": True,
                  "budget_ms": 1000, "step_tools": ["native:hermes:terminal"]})
        with self.assertRaisesRegex(RuntimeError, "native failure"):
            plugins._dispatch_pre_tool_call_hooks("read_file", {})
        aw_gateway._bound.side_effect = OSError("private fixture")
        with patch("sys.stderr") as stderr:
            denied, _ = plugins._dispatch_pre_tool_call_hooks("terminal", {})
        self.assertIn("unavailable", denied)
        self.assertIn("OSError", str(stderr.write.call_args_list))
        self.assertNotIn("private fixture", denied + str(stderr.write.call_args_list))
        native.assert_called_once()

    def test_sdk_lost_scope_denies_selected_tool_and_preserves_unrelated_result(self):
        from aw_hermes_plugin import aw_gateway
        from hermes_cli import middleware

        self.sdk({"event": "tool.after", "step": "redact", "on_error": "report", "replace_result": True,
                  "budget_ms": 1000, "step_tools": ["native:hermes:terminal"]})
        binding = aw_gateway._bound.return_value
        binding.task._active_scope = lambda: False
        binding.task.invoke_native = Mock(side_effect=OSError("private fixture"))
        run = Mock(return_value="native result")
        ids = dict(session_id="session", api_request_id="request", tool_call_id="call")
        denied = middleware.run_tool_execution_middleware("terminal", {}, run, **ids)
        self.assertIn("unavailable", denied)
        binding.task._active_scope = lambda: True
        with patch("agent.tool_executor._commit_tool_result"):
            denied = middleware.run_tool_execution_middleware("terminal", {}, run, **ids)
            self.assertIn("unavailable", denied)
        binding.task._active_scope = lambda: False
        run.assert_not_called()
        self.assertEqual(middleware.run_tool_execution_middleware("read_file", {}, run, **ids), "native result")
        for name, expected in (("terminal", "AW result withheld"), ("read_file", "native result")):
            self.assertEqual(binding.evaluate({"tool_name": name, "extra": {"result": "native result"}}), expected)

        binding.owner.ctx.session_cwd = lambda: None
        payload = {"tool_name": "read_file", "extra": {"result": "native result"}}
        self.assertEqual(binding.evaluate(payload), "native result")
        with self.assertRaises(ValueError):
            binding.evaluate({**payload, "tool_name": "terminal"})

    def test_sdk_native_approval_reaches_the_human_gate(self):
        from hermes_cli.plugins import _get_pre_tool_call_directive_details

        hook = {"event": "tool.before", "step": "ask-rule", "on_error": "report", "budget_ms": 1000}
        manager = self.sdk(hook)
        with patch("hermes_cli.lifecycle.invoke_hook", manager.invoke_hook):
            for action in ("report", "block"):
                hook["on_error"] = action
                details = _get_pre_tool_call_directive_details(
                    "terminal", {}, session_id="session", api_request_id="request", tool_call_id="ask")
                self.assertEqual((details.action, details.message, details.rule_key),
                                 ("approve", "native human approval", "fixture-rule"))

    def test_managed_startup_verifies_lifecycle_and_result_hooks(self):
        from hermes_cli import main as native
        from hermes_cli.plugins_manifest import parse_manifest_file

        installed = self.home / "plugins/aw-native-hooks"
        shutil.copytree(self.plugin_path, installed)
        manifest = parse_manifest_file(installed / "plugin.yaml", installed, "user", "")
        spec = importlib.util.spec_from_file_location("aw_result_launcher", self.plugin_path / "launch.py")
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        lifecycle = {"session.start": "on_session_start", "turn.stop": "on_session_end",
                     "session.end": "on_session_finalize"}

        for strict, after in ((True, "post_tool_call"), (False, "transform_tool_result")):
            with self.subTest(strict=strict):
                launch = self.launch([(event, "observe") for event in lifecycle] +
                                     [("tool.before", "observe"), ("tool.after", "compress")])
                data = json.loads(launch.read_text())
                data["final_result"] = strict
                data["hooks"][-1].update(replace_result=True,
                                         on_error="withhold_result" if strict else "report")
                launch.write_text(json.dumps(data))
                manager = self.manager()

                def dispatch():
                    native._prepare_agent_startup(SimpleNamespace())
                    plugin = next(p for p in manager._plugins.values() if Path(p.manifest.path) == installed)
                    self.assertEqual(Counter(plugin.hooks_registered),
                                     Counter([*lifecycle.values(), "pre_tool_call", after]))
                    for event in lifecycle.values():
                        manager.invoke_hook(event, session_id="session", turn_id="turn",
                                            turn_exit_reason="completed", reason="closed")

                try:
                    with (patch.object(sys, "argv", ["launch.py", "hermes", "chat", "--cli"]),
                          patch.object(native, "main", dispatch),
                          patch.object(native, "_prepare_agent_startup", lambda _: manager._load_plugin(manifest)),
                          patch("hermes_cli.plugins.discover_plugins", lambda: None),
                          patch("hermes_cli.plugins.get_plugin_manager", return_value=manager)):
                        launcher.main()
                finally:
                    manager.unload()
                rows = [json.loads(line)["payload"] for line in self.trace.read_text().splitlines()]
                self.assertEqual([row["hook_event_name"] for row in rows], list(lifecycle.values()))
                self.trace.unlink()
                (self.root / "ready.json").unlink()

    def test_managed_strict_results(self):
        launch = self.launch([("tool.after", "strict")])
        config = json.loads(launch.read_text())
        config["final_result"] = True
        config["hooks"][0].update(on_error="withhold_result", replace_result=True)
        launch.write_text(json.dumps(config))
        manager = self.manager()
        ctx = self.context(manager)
        ctx.on_unload = self.addCleanup
        self.plugin.register(ctx)
        self.check_history(manager)

    def test_sdk_strict_results(self):
        manager = self.sdk({"event": "tool.after", "step": "strict", "on_error": "withhold_result",
                            "budget_ms": 1000})
        self.check_history(manager)

    def check_history(self, manager):
        from agent import tool_executor

        agent = SimpleNamespace(
            session_id="session", _current_api_request_id="request", _current_turn_id="turn",
            _interrupt_requested=False, quiet_mode=False, verbose_logging=False, tool_progress_mode="off", log_prefix="",
            _touch_activity=Mock(), _should_start_quiet_spinner=lambda: False,
            _should_emit_quiet_tool_messages=lambda: False, tool_complete_callback=None,
            tool_progress_callback=None, _subdirectory_hints=SimpleNamespace(check_tool_call=lambda *_: ""),
            _tool_result_content_for_active_model=lambda _, result: result, _vprint=Mock(),
        )
        def calls(*items):
            return SimpleNamespace(tool_calls=[
                SimpleNamespace(id=key, function=SimpleNamespace(name="fixture", arguments=args))
                for key, args in items])

        def unfinished(batch):
            batch.timed_out_indices.add(0)
            agent._interrupt_requested = True
            ref = batch.parsed_calls[2].ref("task")
            ref.emit_post(agent, "before transform", status="blocked", error_type="policy")
            batch.results[2] = tool_executor._ToolOutcome(ref, "final blocked result", 0, True, True)

        messages = []
        with (patch("hermes_cli.lifecycle.has_hook", manager.has_hook),
              patch("hermes_cli.lifecycle.invoke_hook", manager.invoke_hook),
              patch.object(tool_executor, "_flush_session_db_after_tool_progress", return_value=True),
              patch.object(tool_executor._ConcurrentBatch, "run", unfinished)):
            tool_executor.execute_tool_calls_sequential(
                agent, calls(("invalid", "[]")), messages, "task", finalize=False)
            tool_executor.execute_tool_calls_concurrent(
                agent, calls(("timeout", "{}"), ("cancelled", "{}"), ("blocked", "{}"),
                             ("parallel-invalid", "[]")), messages, "task", finalize=False)
            tool_executor.execute_tool_calls_concurrent(
                agent, calls(("skipped", "{}"), ("withhold", "{}")), messages, "task", finalize=False)

        expected = [("invalid", "error"), ("timeout", "timeout"), ("cancelled", "cancelled"),
                    ("blocked", "blocked"), ("parallel-invalid", "error"),
                    ("skipped", "cancelled"), ("withhold", "cancelled")]
        events = [json.loads(row)["payload"]["extra"] for row in self.trace.read_text().splitlines()]
        self.assertEqual([(e["tool_call_id"], e["status"]) for e in events], expected)
        self.assertEqual(events[3]["result"], "final blocked result")
        self.assertEqual([e.get("error_type") for e in events[:5]],
                         ["invalid_tool_arguments", "tool_timeout", "keyboard_interrupt",
                          "policy", "invalid_tool_arguments"])
        self.assertEqual([(row["tool_call_id"], row["content"]) for row in messages],
                         [(key, "AW result withheld" if key == "withhold" else "compact")
                          for key, _ in expected])

    def test_sdk_exit_two_keeps_denial_and_reason(self):
        from aw_hermes_plugin.aw_sdk_attach import SdkBinding

        hook = {"event": "tool.before", "on_error": "report", "budget_ms": 1000}
        task = SimpleNamespace(routes={"hooks": [hook]}, cwd=str(self.root), invoke_native=Mock())
        owner = SimpleNamespace(call=Mock())
        binding = SdkBinding(owner, task, "session")
        values = {"tool_name": "terminal", "args": {}, "session_id": "session"}
        for stdout, reason in [
            (b'{"action":"block","message":"needs a ticket"}', "needs a ticket"),
            (b"", "AW policy blocked the tool"), (b"invalid", "AW policy blocked the tool"),
            (b'{"action":"approve"}', "AW policy blocked the tool"), (b"[]", "AW policy blocked the tool"),
        ]:
            with self.subTest(stdout=stdout):
                owner.call.return_value = (2, stdout, b"")
                directive, _ = binding.invoke(hook, None, "pre_tool_call", values)
                self.assertEqual(directive, {"action": "block", "message": reason})

    def test_sdk_session_start_requires_inline_dispatch(self):
        from aw_hermes_plugin.aw_sdk_attach import SdkAttachment

        ctx = self.context(self.manager())
        ctx.register_hook = Mock()
        wiring = {"endpoint": "/unused", "target": "hermes", "availability": "required", "session_start_enabled": True}

        async def attach():
            return SdkAttachment(ctx, Mock(), "", "", "hermes", 1000)

        with patch("aw_hermes_plugin.aw_sdk_attach.load_descriptor", return_value=wiring):
            with self.assertRaisesRegex(ValueError, "plugins.hook_callback_timeout"):
                asyncio.run(attach())
            ctx.register_hook.assert_not_called()
            (self.home / "config.yaml").write_text("plugins:\n  hook_callback_timeout: 0\n")
            owner = asyncio.run(attach())
            owner.turns_installed = lambda: True
            routes = {"hooks": [{"event": "session.start", "budget_ms": 1000}]}
            self.assertTrue(owner.callbacks_installed(routes))
            (self.home / "config.yaml").write_text("plugins:\n  hook_callback_timeout: 60\n")
            self.assertFalse(owner.callbacks_installed(routes))

    def test_concurrent_session_starts_reach_both_protected_sdk_turns(self):
        from aw_hermes_plugin import aw_gateway, aw_sdk_attach

        manager = self.manager()
        ctx = self.context(manager)
        ctx._manager, ctx.register_rpc, ctx.on_unload = manager, Mock(), self.addCleanup
        ctx.session_cwd = lambda: str(Path.cwd())
        self.plugin.register(ctx)
        owner = Mock(ctx=ctx)
        owner.instance.capabilities = {"events": {"session.start": ["observe"]}}
        owner.call = lambda fn, *args, timeout: fn(*args)
        hook = {"event": "session.start", "step": "start", "budget_ms": 1000}
        (self.home / "config.yaml").write_text("plugins:\n  hook_callback_timeout: 0\n")
        overlap = Barrier(2, timeout=5)
        observed = []

        def invoke(step, payload):
            overlap.wait()
            observed.append((step, payload))
            return 0, b"{}", b""

        task = SimpleNamespace(routes={"hooks": [hook]}, cwd=ctx.session_cwd(), invoke_native=invoke)
        turns = {session: Mock() for session in ("one", "two")}
        for session, turn in turns.items():
            turn.session = session
            turn.binding = None
            turn.workspace.return_value = str(Path.cwd())
            turn.owner.lifecycle_events.return_value = {"session.start"}
            turn.resolve.return_value = aw_sdk_attach.SdkBinding(owner, task, session)
        with (patch.object(aw_sdk_attach, "SdkAttachment", return_value=owner),
              patch.object(aw_gateway, "_attachment", None),
              patch.object(aw_gateway, "_guard_manager"),
              patch.dict(aw_gateway._deferred, turns)):
            self.plugin.start_sdk(SimpleNamespace(config=SimpleNamespace(multiplex_profiles=False)),
                                  "/config", "/descriptor", "hermes", 1000)
            manager.invoke_hook("on_session_start", session_id="unowned")
            for turn in turns.values():
                turn.resolve.assert_not_called()
            with ThreadPoolExecutor(max_workers=2) as pool:
                calls = [pool.submit(manager.invoke_hook, "on_session_start", session_id=session)
                         for session in turns]
                for call in calls:
                    call.result(timeout=10)
            self.assertCountEqual(observed, [
                (hook, {"hook_event_name": "on_session_start", "session_id": session, "cwd": task.cwd})
                for session in turns
            ])

    def test_zero_tool_turn_checks_current_routes_before_opening_a_task(self):
        from aw_hermes_plugin import aw_gateway, aw_sdk_attach
        from aw_hermes_plugin.aw_gateway_lifecycle import GatewayLifecycle

        async def attach():
            return aw_sdk_attach.SdkAttachment(
                SimpleNamespace(session_cwd=lambda: str(self.root)), Mock(), "", "", "hermes", 1000)

        with patch.object(aw_sdk_attach, "load_descriptor",
                          return_value={"endpoint": "/unused", "target": "hermes", "availability": "required"}):
            owner = asyncio.run(attach())
        owner.call = lambda fn, *args, timeout: asyncio.run(fn(*args))
        handle = {"key": {"request_id": "gateway"}}
        routes = {"hooks": [{"event": "tool.before"}]}
        owner.instance.connection = {"identity": {}, "handle": handle, "routes": routes}
        owner.instance._registration = AsyncMock(return_value={
            "state": "ready", "handle": handle, "routes": routes})
        turn = aw_sdk_attach.SdkTurn(owner, "session", "request", "admission")
        hooks = dict(GatewayLifecycle().hooks())
        with (patch.dict(aw_gateway._deferred, {"session": turn}),
              patch.object(turn, "resolve") as resolve,
              patch.object(aw_sdk_attach.SdkTurn, "admit") as admit):
            def complete():
                hooks["on_session_end"](session_id="session", turn_id="turn", turn_exit_reason="completed")

            hooks["on_session_start"](session_id="session")
            complete()
            hooks["on_session_finalize"](session_id="session")
            resolve.assert_not_called()
            admit.assert_not_called()

            # An idle update adds a terminal observer to the same registration.
            owner.instance._registration.return_value["routes"] = {"hooks": [{"event": "turn.stop"}]}
            resolve.return_value.observers = {"turn.stop"}
            complete()
            resolve.assert_called_once()
            resolve.return_value.observe.assert_called_once_with("turn.stop", {
                "hook_event_name": "on_session_end", "session_id": "session", "cwd": str(self.root),
                "turn_id": "turn", "reason": "completed"})
            owner.instance._registration.assert_awaited_with({}, {"action": "query", "key": handle["key"]})
            hooks["on_session_finalize"](session_id="session")
            admit.assert_not_called()

    def test_end_only_sdk_finalizes_in_the_recorded_workspace(self):
        from aw_hermes_plugin import aw_gateway, aw_sdk_attach
        from aw_hermes_plugin.aw_gateway_lifecycle import GatewayLifecycle

        workspace = str(self.root)
        owner = SimpleNamespace(ctx=SimpleNamespace(session_cwd=lambda: workspace),
                                failed=Mock(is_set=lambda: False),
                                lifecycle_events=lambda: {"session.end"})
        hooks = dict(GatewayLifecycle().hooks())
        for session, terminal in [("completed", {"turn_id": "t", "turn_exit_reason": "completed"}),
                                  ("interrupted", {})]:
            with self.subTest(session=session):
                turn = aw_sdk_attach.SdkTurn(owner, session, "request", "admission")
                binding = Mock()
                def admit(closing, make_binding, workspace=None):
                    self.assertEqual(workspace, str(self.root))
                    closing.binding = binding

                with (patch.dict(aw_gateway._deferred, {session: turn}),
                      patch.object(turn, "resolve") as resolve):
                    hooks["on_session_start"](session_id=session)
                    hooks["on_session_end"](session_id=session, **terminal)
                    resolve.assert_not_called()
                with patch.object(aw_sdk_attach.SdkTurn, "admit", admit):
                    hooks["on_session_finalize"](session_id=session, reason="closed")
                    hooks["on_session_finalize"](session_id=session, reason="closed")
                binding.observe.assert_called_once_with("session.end", {
                    "hook_event_name": "on_session_finalize", "session_id": session,
                    "cwd": workspace, "reason": "closed"})

    def test_sdk_model_switch_rebuild_reports_one_session_start(self):
        from agent.conversation_loop import _restore_or_build_system_prompt
        from aw_hermes_plugin import aw_gateway, aw_sdk_attach

        (self.home / "config.yaml").write_text("plugins:\n  hook_callback_timeout: 0\n")
        manager = self.manager()
        ctx = self.context(manager)
        from aw_hermes_plugin.aw_gateway_lifecycle import GatewayLifecycle
        for name, fn in GatewayLifecycle().hooks():
            ctx.register_hook(name, fn)

        first, resumed = Mock(session="same"), Mock(session="same")
        for turn in (first, resumed):
            turn.resolve.return_value.observers = {"session.start"}
            turn.binding = None
            turn.workspace.return_value = str(Path.cwd())
            turn.owner.lifecycle_events.return_value = {"session.start"}
        agent = SimpleNamespace(session_id="same", model="model-a", platform="cli",
                                tools=[], _session_db=Mock())
        agent._build_system_prompt = lambda _: f"Hermes\n\nModel: {agent.model}"
        with (patch.dict(aw_gateway._deferred, {agent.session_id: first}),
              patch("hermes_cli.lifecycle.invoke_hook", wraps=manager.invoke_hook) as dispatch):
            _restore_or_build_system_prompt(agent, None, [])
            agent._session_db.get_session.return_value = {"system_prompt": agent._cached_system_prompt}
            agent.model = "model-b"
            aw_gateway._deferred[agent.session_id] = resumed
            _restore_or_build_system_prompt(agent, None, [{"role": "user", "content": "continue"}])

        self.assertEqual([c.kwargs["model"] for c in dispatch.call_args_list
                          if c.args == ("on_session_start",)], ["model-a", "model-b"])
        first.resolve.return_value.observe.assert_called_once()
        event, native = first.resolve.return_value.observe.call_args.args
        self.assertEqual((event, native["session_id"]), ("session.start", agent.session_id))
        resumed.resolve.assert_not_called()

    def test_sdk_before_budget_must_fit_hermes_callback_timeout(self):
        from aw_hermes_plugin.aw_sdk_attach import SdkAttachment

        owner = SimpleNamespace(interactive=False, verify_hooks=Mock(), turns_installed=lambda: True, wait_ms=3000,
                                instance=SimpleNamespace(capabilities={"events": ["tool.before", "tool.after"]}))
        def installed(event, budget):
            return SdkAttachment.callbacks_installed(owner, {"hooks": [{"event": event, "budget_ms": budget}]})

        with patch("hermes_cli.plugins._resolve_hook_callback_timeout", return_value=30) as timeout:
            self.assertTrue(installed("tool.before", 25000))
            self.assertFalse(installed("tool.before", 25001))
            self.assertFalse(installed("tool.before", 45000))
            self.assertTrue(installed("tool.after", 55000))
            timeout.return_value = 8.001
            self.assertTrue(installed("tool.before", 3001))
            self.assertFalse(installed("tool.before", 3002))
            timeout.return_value = 0
            self.assertTrue(installed("tool.before", 55000))

    def test_sdk_before_budget_includes_each_approval_window(self):
        from aw_hermes_plugin.aw_approval import valid_routes
        hook = {"event": "tool.before", "ask": True, "event_tools": ["native:hermes:terminal"]}
        routes = {"hooks": [hook, hook], "events": {"tool.before": {
            "budget_ms": 1000, "approval_timeout_ms": 12000}}}
        self.assertTrue(valid_routes(routes, 30))
        self.assertFalse(valid_routes(routes, 29.9))
        self.assertTrue(valid_routes(routes, 0))
        hook["event_tools"] = ["*"]
        self.assertFalse(valid_routes(routes, 0))

    def test_sdk_native_approval_timeout_covers_permission_budget(self):
        from aw_hermes_plugin.aw_approval import valid_routes
        routes = {"hooks": [{"event": "permission.request", "event_tools": ["native:hermes:terminal"]}],
                  "events": {"permission.request": {"budget_ms": 5000, "approval_timeout_ms": 60000}}}
        with patch("tools.approval_context._get_approval_timeout", return_value=69):
            self.assertFalse(valid_routes(routes, 0))
        with patch("tools.approval_context._get_approval_timeout", return_value=70):
            self.assertTrue(valid_routes(routes, 0))

    def test_identical_native_waiters_reprompt_after_exact_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from queue import Queue
        from threading import Event
        from tools import approval, approval_gateway_wait as gateway

        first_session = "native-overlap"
        data = {"command": "printf approval", "description": "test", "pattern_keys": ["fixture"]}
        deliveries, following = Queue(), Event()
        original = gateway._await_coalesced_leader

        def follow(*args):
            following.set()
            return original(*args)

        with (patch.object(gateway, "_await_coalesced_leader", side_effect=follow),
              patch.object(gateway._ctx, "_get_approval_timeout", return_value=5),
              ThreadPoolExecutor(max_workers=2) as workers):
            first = workers.submit(gateway._await_gateway_decision, first_session, deliveries.put, data)
            first_id = deliveries.get(timeout=3)["request_id"]
            second = workers.submit(gateway._await_gateway_decision, first_session, deliveries.put, data)
            self.assertTrue(following.wait(3))
            self.assertEqual(approval.resolve_gateway_approval("another", "once", request_id=first_id), 0)
            self.assertEqual(approval.resolve_gateway_approval(first_session, "once", request_id=first_id), 1)
            second_id = deliveries.get(timeout=3)["request_id"]
            self.assertNotEqual(first_id, second_id)
            self.assertEqual(approval.resolve_gateway_approval(first_session, "once", request_id=first_id), 0)
            self.assertEqual(approval.resolve_gateway_approval(first_session, "deny", request_id=second_id), 1)
            self.assertEqual([first.result(3)["choice"], second.result(3)["choice"]], ["once", "deny"])
        self.assertIsNone(approval.get_pending_gateway_approval(first_session))

    def test_sdk_registration_reserves_turn_stop_admission_and_sequential_hook_time(self):
        from aw_hermes_plugin.aw_sdk_attach import SdkAttachment

        async def attach():
            return SdkAttachment(None, Mock(), "", "", "hermes", 3000)

        with (patch("aw_hermes_plugin.aw_sdk_attach.load_descriptor",
                    return_value={"endpoint": "/unused", "target": "hermes", "availability": "required"}),
              patch("hermes_cli.plugins._resolve_hook_callback_timeout", return_value=30) as timeout):
            owner = asyncio.run(attach())
            owner.turns_installed = lambda: True
            self.assertEqual(owner.instance.callback_windows,
                             {"tool.before": {"max_hook_budget_ms": 25000},
                              "turn.stop": {"available_ms": 22000, "per_hook_overhead_ms": 5000}})
            hook = {"event": "turn.stop", "budget_ms": 6000}
            routes = {"hooks": [hook, hook]}
            self.assertTrue(owner.callbacks_installed(routes))
            hook["budget_ms"] += 1
            self.assertFalse(owner.callbacks_installed(routes))
            timeout.return_value = 0
            self.assertEqual(asyncio.run(attach()).instance.callback_windows, {})
            self.assertTrue(owner.callbacks_installed(routes))

    def test_sdk_mixed_routes_keep_independent_pre_tool_and_shared_turn_budgets(self):
        from aw_hermes_plugin.aw_sdk_attach import SdkAttachment

        owner = SimpleNamespace(interactive=False, verify_hooks=Mock(), turns_installed=lambda: True, wait_ms=3000,
                                instance=SimpleNamespace(capabilities={"events": ["tool.before", "turn.stop"]}))
        before = {"event": "tool.before", "budget_ms": 25000}
        stop = {"event": "turn.stop", "budget_ms": 1000}
        routes = {"hooks": [before, before, stop]}
        with patch("hermes_cli.plugins._resolve_hook_callback_timeout", return_value=30):
            self.assertTrue(SdkAttachment.callbacks_installed(owner, routes))
            before["budget_ms"] = 25001
            self.assertFalse(SdkAttachment.callbacks_installed(owner, routes))
            before["budget_ms"], stop["budget_ms"] = 25000, 17001
            self.assertFalse(SdkAttachment.callbacks_installed(owner, routes))
            stop["budget_ms"] = 17000
            self.assertTrue(SdkAttachment.callbacks_installed(owner, routes))

    def test_sdk_release_failure_preserves_turn_and_retries_at_close(self):
        from aw_hermes_plugin import aw_sdk_attach
        from aw_sdk import Admission
        from aw_sdk.client import Task
        from gateway import session_finite, session_runtime_workers

        async def run():
            with patch.object(aw_sdk_attach, "load_descriptor", return_value={"endpoint": "/unused", "target": "hermes", "availability": "required"}):
                owner = aw_sdk_attach.SdkAttachment(None, Mock(), "", "", "hermes", 1000)
            task = Task(owner.instance, {"identity": {}})
            task.binding = {"instance_id": "scope"}
            owner.instance.tasks.add(task)
            turns = []

            async def execute(*_):
                turns[0].scope = Admission(owner.instance, events=["tool.before"])
                turns[0].scope.task = task
                return "native result"

            with (patch.object(session_finite, "execute_finite_admission", execute),
                  patch.object(session_runtime_workers, "start_turn_worker"),
                  patch("gateway.session_managed_worker.managed_policy", return_value=None),
                  patch.object(owner.instance, "listen"),
                  patch("aw_sdk.client.rpc", new=AsyncMock(side_effect=[OSError("private fixture"), {}])) as release):
                owner.install(lambda: None, turns.append, turns.remove, lambda: not turns)
                with self.assertLogs(level="WARNING") as logs:
                    result = await session_finite.execute_finite_admission(
                        SimpleNamespace(), SimpleNamespace(session_id="session"), {"admission_id": "turn"})
                self.assertEqual(result, "native result")
                self.assertFalse(turns)
                self.assertNotIn("private fixture", str(logs.output))
                self.assertFalse(task._active_scope())
                self.assertIn(task, owner.instance._releases)
                self.assertIn(task, owner.instance.tasks)
                await owner.close()
                self.assertTrue(task.closed)
                self.assertEqual(release.await_count, 2)

        asyncio.run(run())
