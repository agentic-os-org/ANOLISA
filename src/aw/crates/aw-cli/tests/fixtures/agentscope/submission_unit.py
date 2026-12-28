"""Dependency-free boundary tests; native SDK acceptance is a separate suite."""
import asyncio
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from contextlib import aclosing
from contextvars import ContextVar
from unittest.mock import patch


class Msg:
    def __init__(self, role, content):
        self.role, self.content = role, content


class TextBlock:
    def __init__(self, text):
        self.text = text


class Agent:
    """Minimal native callback seam, deliberately no SDK adoption claim."""
    def __init__(self, *, state, middlewares):
        self.state, self.middlewares = state, middlewares
        self.model_calls = 0

    async def reply_stream(self, inputs=None, structured_schema=None, yield_final_msg=False):
        async def model():
            self.model_calls += 1
            yield "model-result"
        async for item in self.middlewares[0].on_reply(self, {"inputs": inputs}, model):
            yield item

    async def reply(self, inputs=None, structured_schema=None):
        result = None
        async for item in Agent.reply_stream(self, inputs, structured_schema):
            result = item
        return result


for name, members in {
    "agentscope": {}, "agentscope.agent": {"Agent": Agent},
    "agentscope.model": {"OpenAIChatModel": object},
    "agentscope.message": {"Msg": Msg, "TextBlock": TextBlock},
    "agentscope.middleware": {"MiddlewareBase": object},
    "agentscope.tool": {"ToolChunk": object, "ToolResponse": object},
    "agentscope.event": {name: type(name, (), {}) for name in [
        "ExternalExecutionResultEvent", "UserConfirmResultEvent", "UserInterruptEvent"]},
}.items():
    module = types.ModuleType(name)
    module.__dict__.update(members)
    sys.modules[name] = module


class Diagnostic:
    def __init__(self, *args):
        pass
    @staticmethod
    def _diagnostic(data):
        pass
    def _log_failure(self, error):
        pass


module = types.ModuleType("aw_agentscope")
module.AwToolMiddleware = Diagnostic
module._encode_payload = json.dumps
sys.modules["aw_agentscope"] = module
NATIVE = Path(__file__).resolve().parents[5] / "crates/aw-adapter/native"
sys.path[:0] = [str(NATIVE / "agentscope"), str(NATIVE / "qwenpaw")]
import aw_submission as bridge
from aw_scope_ledger import AwTaskScope, CallbackFailure
import aw_scope_ledger as ledger


class Scope:
    def __init__(self):
        self.closed = False
        self.failed = False
        self.execution = None
        self.cleanup_task = None
        self.tasks = set()
        self.reservation = None
        self.calls = []
        self.mode = "allow"
        self.entered = asyncio.Event()
    async def invoke(self, hook, payload, timeout):
        self.calls.append((hook, payload, timeout))
        self.entered.set()
        mode = self.mode[hook["step"]] if isinstance(self.mode, dict) else self.mode
        if mode == "cancel":
            await asyncio.Future()
        if mode == "timeout":
            raise TimeoutError()
        if mode == "pipe":
            raise BrokenPipeError()
        if mode == "lost":
            self.closed = True
            raise TimeoutError()
        return {"allow": (0, b"", b""), "deny": (2, b"", b""),
                "error": (1, b"", b""), "invalid": (0, b"{}", b"")}[mode]
    async def release(self):
        pass
    async def close(self):
        await asyncio.sleep(.001)
        self.closed = True


class Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.scopes = []
        async def open_scope(config, execution_factory=None):
            scope = Scope()
            scope.mode = self.mode
            scope.config = config
            self.scopes.append(scope)
            return scope
        self.mode = "allow"
        self.patch = patch.object(bridge, "open_turn_scope", open_scope)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.hooks = [{"event": "input.submit", "step": name, "on_error": "block", "budget_ms": 1000}
                      for name in ["prompt", "pii"]]
        self.config = {"hooks": self.hooks}
        self.agent = self.make("session")

    def make(self, session):
        return bridge.AwSubmissionAgent(aw_config=self.config,
            state=types.SimpleNamespace(session_id=session),
            middlewares=[bridge.AwSubmissionMiddleware(self.config)])

    def user(self, text="hello"):
        return Msg("user", [TextBlock(text)])

    async def test_optional_worker_can_start_another_reply_after_service_loss(self):
        self.config.update(native_fallback=True, hooks=[])
        async def lost(scope):
            scope.closed = False
            scope.reservation = "retained"
        with patch.object(bridge, "close_turn_scope", lost):
            self.assertEqual(await self.agent.reply(self.user()), "model-result")
        with patch.object(bridge, "open_turn_scope", side_effect=CallbackFailure("unavailable")):
            self.assertEqual(await self.agent.reply(self.user()), "model-result")
            self.agent._aw_execution_factory = object()
            with self.assertRaises(CallbackFailure):
                await self.agent.reply(self.user())
        self.assertEqual(self.agent.model_calls, 2)

    async def test_optional_reply_respects_pending_native_drain_and_failed_revocation(self):
        from aw_execution import AwExecution
        self.config.update(native_fallback=True, hooks=[])
        previous = AwTaskScope(self.config)
        previous.closed = True
        pending = asyncio.create_task(asyncio.Event().wait())
        previous.tasks.add(pending)
        with patch.object(ledger, "_unclosed_scopes", {previous}), patch.object(
            bridge, "open_turn_scope", ledger.open_turn_scope
        ):
            try:
                with self.assertRaisesRegex(CallbackFailure, "aw_scope_cleanup_failed"):
                    await self.agent.reply(self.user())
                self.assertEqual(self.agent.model_calls, 0)
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            previous.reservation = "earlier-reply"
            previous.execution = AwExecution(None)
            previous.execution.failed = True
            with self.assertRaisesRegex(CallbackFailure, "aw_private_cleanup_failed_restart_worker"):
                await self.agent.reply(self.user())
            self.assertEqual(self.agent.model_calls, 0)
            self.assertEqual(previous.reservation, "earlier-reply")

    async def test_unconfigured_model_calls_keep_the_native_handler(self):
        with patch.object(self.agent, "_aw_model_boundary", side_effect=AssertionError):
            async with self.agent._aw_reply():
                self.assertNotIn("_call_model", vars(self.agent))
                self.assertNotIn("_model_call_middlewares", vars(self.agent))
                self.assertNotIn("aw_model", sys.modules)

    async def test_model_callback_decisions_and_reuse(self):
        self.hooks[:] = [
            dict(event="model.before_request", step=action, on_error=action, budget_ms=ms)
            for action, ms in [("report", 100), ("block", 2000)]
        ]
        agent = self.agent
        agent.state.reply_id = "turn"
        agent._model_call_middlewares = []
        agent.model = object()
        agent.model_config = types.SimpleNamespace(fallback_model=None)

        async def client(model, check):
            return check

        async def infer(agent):
            async def send(current_model):
                await current_model({"model": "fixture"})
                agent.model_calls += 1
            return await agent._model_call_middlewares[-1].on_model_call(
                agent, {"current_model": agent.model}, send,
            )

        async def attempt(report, block, expected=None, *, elapsed=0.1):
            self.mode = {"report": report, "block": block}
            before = agent.model_calls
            async def dispatch():
                async with agent._aw_reply():
                    await agent._call_model()
            with patch("aw_model.monotonic", side_effect=[0, 0, elapsed]):
                if expected:
                    with self.assertRaisesRegex(*expected):
                        await dispatch()
                else:
                    await dispatch()
            self.assertEqual(agent.model_calls - before, int(expected is None))
            scope = self.scopes[-1]
            self.assertTrue(scope.closed)
            self.assertEqual([(h["step"], timeout) for h, _, timeout in scope.calls],
                             [("report", 3.1)] if report in {"deny", "lost"} or elapsed >= 3.1
                             else [("report", 3.1), ("block", 3.0)])
            self.assertNotIn("_call_model", vars(agent))

        versions = {"agentscope": "2.0.6", "openai": "3.46.0", "httpx2": "2.17.0"}
        veto = (bridge.ModelRequestDenied, "blocked by AW policy")
        with patch.dict(sys.modules), patch.object(Agent, "_call_model", infer, create=True), \
                patch("importlib.metadata.version", versions.__getitem__), \
                patch("aw_model.checked_client", client):
            for fault in ("timeout", "invalid", "error", "pipe"):
                await attempt(fault, "allow")
            await attempt("timeout", "deny", veto)
            await attempt("allow", "allow")
            await attempt("deny", "allow", veto)
            await attempt("lost", "allow", (CallbackFailure, "aw_model_scope_changed"))
            await attempt("allow", "timeout", (bridge.ModelRequestDenied, "check failed"))
            await attempt("timeout", "allow", (bridge.ModelRequestDenied, "check failed"), elapsed=3.1)
            await attempt("allow", "allow")

    async def test_private_redaction_cannot_change_model_metadata(self):
        scope = AwTaskScope({})
        scope.handle = {}
        scope.execution = object()

        def redact(payload):
            payload["model_request"]["model"] = "other"
            return payload

        request = {"model_request": {"model": "original"}}
        with patch("aw_execution.public_value", redact):
            with self.assertRaisesRegex(CallbackFailure, "aw_model_metadata_changed"):
                await scope.invoke({"event": "model.before_request"}, request, 1)
        self.assertEqual(request["model_request"]["model"], "original")

    async def test_start_is_shared_by_restored_agents_and_bound_to_the_worker(self):
        self.config["binding"] = "start-fixture"
        self.hooks[:] = [{"event": "session.start", "step": "start", "on_error": "report", "budget_ms": 200}]
        await asyncio.gather(*(self.make(session).reply(self.user()) for session in ["one", "two", "one"]))
        await self.make("one").reply(self.user())
        events = [payload for scope in self.scopes for _, payload, _ in scope.calls]
        self.assertCountEqual(events, [
            {"event": "session.start", "seam": "on_reply", "session_id": session} for session in ["one", "two"]
        ])
        self.config["binding"] = "another-binding"
        await self.make("one").reply(self.user())
        self.assertEqual(len(self.scopes[-1].calls), 1)

    async def test_start_observers_share_one_subprocess_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            helper = Path(directory) / "helper"
            starts = Path(directory) / "starts"
            helper.write_text(f"#!{sys.executable}\n"
                              "import os, sys, time\n"
                              "from pathlib import Path\n"
                              f"with Path({str(starts)!r}).open('a') as log:\n"
                              "    print(os.getpid(), sys.argv[sys.argv.index('--step')+1], file=log)\n"
                              "time.sleep(30)\n")
            helper.chmod(0o700)
            scope = AwTaskScope({"executable": str(helper), "binding": "shared-deadline"})
            scope.handle = {"id": "scope"}
            hooks = [{"event": "session.start", "step": name, "on_error": "report", "budget_ms": 100}
                     for name in ["first", "second"]]
            await bridge._observe(scope, hooks, {"event": "session.start", "session_id": "same"})
            pid, step = starts.read_text().split()
            self.assertEqual(step, "first")
            self.assertFalse(Path(f"/proc/{pid}").exists())

    async def test_another_agent_waits_for_the_same_pending_start(self):
        self.config["binding"] = "pending-start-fixture"
        self.hooks[:] = [{"event": "session.start", "step": "start", "on_error": "report", "budget_ms": 200}]
        self.mode = "cancel"
        first = asyncio.create_task(self.agent.reply(self.user()))
        while not self.scopes:
            await asyncio.sleep(0)
        await self.scopes[0].entered.wait()
        other = self.make("session")
        waiting = asyncio.create_task(other.reply(self.user()))
        while len(self.scopes) < 2:
            await asyncio.sleep(0)
        self.assertEqual(other.model_calls, 0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(waiting, 1)
        self.assertEqual(other.model_calls, 1)
        self.assertEqual(self.scopes[1].calls, [])

    async def test_steps_share_identity_and_budget_turns_recover(self):
        await self.agent.reply(self.user())
        first = self.scopes[-1]
        self.assertTrue(first.closed)
        self.assertEqual(first.calls[0][1], first.calls[1][1])
        self.assertGreaterEqual(first.calls[0][2], first.calls[1][2])
        self.mode = "deny"
        with self.assertRaises(bridge.SubmissionDenied):
            await self.agent.reply(self.user())
        self.assertTrue(self.scopes[-1].closed)
        self.assertEqual(self.agent.model_calls, 1)
        self.mode = "allow"
        await self.agent.reply(self.user())
        self.assertNotEqual(first.calls[0][1]["aw_turn_id"], self.scopes[-1].calls[0][1]["aw_turn_id"])

    async def test_failure_policies(self):
        for mode in ["error", "invalid", "timeout"]:
            for policy in ["block", "report"]:
                with self.subTest(mode=mode, policy=policy):
                    self.mode = mode
                    for hook in self.hooks:
                        hook["on_error"] = policy
                    before = self.agent.model_calls
                    if policy == "block":
                        with self.assertRaises(bridge.SubmissionDenied):
                            await self.agent.reply(self.user())
                    else:
                        await self.agent.reply(self.user())
                    self.assertEqual(self.agent.model_calls - before, int(policy == "report"))
                    self.assertTrue(self.scopes[-1].closed)
                    self.assertEqual(len(self.scopes[-1].calls), 2 if policy == "report" else 1)

    async def test_encoding_failure_obeys_each_hook_policy(self):
        for policies in [("report", "report"), ("block", "report"), ("report", "block")]:
            with self.subTest(policies=policies):
                for hook, policy in zip(self.hooks, policies):
                    hook["on_error"] = policy
                before = self.agent.model_calls
                with patch.object(module, "_encode_payload", side_effect=CallbackFailure("native_input_limit")) as encode:
                    if "block" in policies:
                        with self.assertRaises(bridge.SubmissionDenied):
                            await self.agent.reply(self.user("x" * 1024 * 1024))
                    else:
                        await self.agent.reply(self.user("x" * 1024 * 1024))
                self.assertEqual(self.agent.model_calls - before, int("block" not in policies))
                self.assertEqual(encode.call_count, 1 if policies[0] == "block" else 2)
                self.assertEqual(self.scopes[-1].calls, [])
                self.assertTrue(self.scopes[-1].closed)

    async def test_shapes_history_and_system(self):
        inputs = [Msg("system", [TextBlock("system")]), Msg("assistant", [TextBlock("history")]),
                  Msg("assistant", [object()]), self.user("a"), self.user("b")]
        await self.agent.reply(inputs)
        self.assertEqual(self.scopes[-1].calls[0][1]["input_text"], "a\nb")
        for value in [None, [], inputs[0], inputs[1], inputs[2]]:
            await self.agent.reply(value)
            self.assertEqual(self.scopes[-1].calls, [])
        for value in ["string", object(), [self.user(), object()], Msg("user", [object()])]:
            with self.assertRaises(ValueError):
                await self.agent.reply(value)
            self.assertTrue(self.scopes[-1].closed)

    async def test_cancel_concurrent_and_recovery(self):
        self.mode = "cancel"
        task = asyncio.create_task(self.agent.reply(self.user()))
        while not self.scopes:
            await asyncio.sleep(0)
        await self.scopes[-1].entered.wait()
        with self.assertRaises(CallbackFailure):
            await self.agent.reply(self.user())
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(self.scopes[-1].closed)
        self.assertEqual(self.agent.model_calls, 0)
        self.mode = "allow"
        await self.agent.reply(self.user())

    async def test_cancelled_open_collects_handle_and_closes_before_return(self):
        entered, release = asyncio.Event(), asyncio.Event()
        scopes = []
        async def open_scope(scope):
            scopes.append(scope)
            entered.set()
            await release.wait()
            scope.handle = {"committed": True}
        async def command(scope, action, *args):
            self.assertEqual(action, "close")
            self.assertIsNotNone(scope.handle)
            return 0, b"", b""
        with patch.object(AwTaskScope, "open", open_scope), patch.object(AwTaskScope, "_command", command):
            task = asyncio.create_task(ledger.open_turn_scope({}))
            await entered.wait()
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            release.set()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(scopes[0].closed)
        self.assertNotIn(scopes[0], ledger._unclosed_scopes)

    async def test_scope_cancels_tools_before_releasing_ledger(self):
        scope = AwTaskScope({})
        scope.handle = {"fixture": True}
        scope.invocations["call"] = 1
        stopped = asyncio.Event()
        entered = asyncio.Event()
        async def tool():
            try:
                entered.set()
                await asyncio.Future()
            finally:
                stopped.set()
        task = asyncio.create_task(tool())
        scope.tasks.add(task)
        await entered.wait()
        commands = []
        async def command(action, *args):
            self.assertTrue(stopped.is_set())
            commands.append(action)
            return 0, b"", b""
        scope._command = command
        await scope.close()
        self.assertTrue(scope.closed)
        self.assertTrue(task.done())
        self.assertEqual(scope.invocations, {})
        self.assertEqual(commands, ["finish", "close"])

    async def test_scope_waits_for_already_cancelled_tool_teardown(self):
        scope = AwTaskScope({})
        scope.handle = {"fixture": True}
        entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        stopped = False
        async def tool():
            nonlocal stopped
            try:
                entered.set()
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()
                stopped = True
        async def command(action, *args):
            self.assertTrue(stopped)
            return 0, b"", b""
        scope._command = command
        task = asyncio.create_task(tool())
        scope.tasks.add(task)
        await entered.wait()
        task.cancel()
        await cleaning.wait()
        closing = asyncio.create_task(scope.close())
        await asyncio.sleep(0)
        release.set()
        await closing
        self.assertTrue(stopped)
        self.assertTrue(scope.closed)

    async def test_stream_close_drains_nested_tool_in_its_context(self):
        cleaning, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
        identity = ContextVar("test_invocation")
        async def tool():
            token = identity.set("tool")
            try:
                yield "partial"
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()
                identity.reset(token)
                stopped.set()
        async def toolkit():
            try:
                async for item in tool():
                    yield item
            except asyncio.CancelledError:
                yield "interrupted"
            finally:
                yield "final-response"
        async def native(agent, *args):
            async for item in toolkit():
                yield item
        async def consume():
            async with aclosing(self.agent.reply_stream(self.user())) as stream:
                self.assertEqual(await anext(stream), "partial")
        with patch.object(Agent, "reply_stream", native):
            consumer = asyncio.create_task(consume())
            try:
                await asyncio.wait_for(cleaning.wait(), 1)
                self.assertTrue(self.agent._aw_busy)
                self.assertFalse(self.scopes[-1].closed)
                with self.assertRaises(CallbackFailure):
                    await self.agent.reply(self.user())
                consumer.cancel()
                await asyncio.sleep(0)
                consumer.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(consumer, 1)
            finally:
                release.set()
                await asyncio.gather(consumer, return_exceptions=True)
        self.assertTrue(stopped.is_set())
        self.assertTrue(self.scopes[-1].closed)
        await self.agent.reply(self.user())

    async def test_stream_demand_and_native_error(self):
        steps = []
        async def native(agent, *args):
            steps.append("first")
            yield "first"
            steps.append("second")
            yield "second"
            raise ValueError("native failure")
        with patch.object(Agent, "reply_stream", native):
            async with aclosing(self.agent.reply_stream(self.user())) as stream:
                self.assertEqual(await anext(stream), "first")
                await asyncio.sleep(0)
                self.assertEqual(steps, ["first"])
                self.assertEqual(await anext(stream), "second")
                with self.assertRaisesRegex(ValueError, "native failure"):
                    await anext(stream)
        self.assertTrue(self.scopes[-1].closed)

    async def test_normal_and_explicit_close_surface_failed_cleanup(self):
        async def fail_close(scope):
            scope.closed = False
        with patch.object(Scope, "close", fail_close):
            with self.assertRaisesRegex(CallbackFailure, "aw_scope_cleanup_failed"):
                await self.agent.reply(self.user())
            stream = self.agent.reply_stream(self.user())
            await anext(stream)
            with self.assertRaisesRegex(CallbackFailure, "aw_scope_cleanup_failed"):
                await stream.aclose()
        self.assertFalse(self.agent._aw_busy)
        await self.agent.reply(self.user())

    async def test_cancellation_survives_failed_cleanup(self):
        async def fail_close(scope):
            scope.closed = False
        self.mode = "cancel"
        with patch.object(Scope, "close", fail_close):
            task = asyncio.create_task(self.agent.reply(self.user()))
            while not self.scopes:
                await asyncio.sleep(0)
            await self.scopes[-1].entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.agent._aw_busy)

    async def test_native_exception_survives_failed_cleanup(self):
        async def fail_close(scope):
            scope.closed = False
        with patch.object(Scope, "close", fail_close):
            with self.assertRaises(ValueError):
                await self.agent.reply(object())
        self.assertFalse(self.agent._aw_busy)
        await self.agent.reply(self.user())

    async def test_stream_close_and_agent_isolation(self):
        stream = self.agent.reply_stream(self.user())
        await anext(stream)
        scope = self.scopes[-1]
        await stream.aclose()
        self.assertTrue(scope.closed)
        other = self.make("other")
        await asyncio.gather(self.agent.reply(self.user()), other.reply(self.user()))
        self.assertEqual({scope.calls[0][1]["session_id"] for scope in self.scopes[-2:]}, {"session", "other"})
        self.assertTrue(all(scope.closed for scope in self.scopes))


if __name__ == "__main__":
    unittest.main()
