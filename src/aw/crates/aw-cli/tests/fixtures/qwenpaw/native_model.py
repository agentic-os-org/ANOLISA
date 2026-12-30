"""Real QwenPaw replies through the resident Scope and a local Chat Completions server."""

import asyncio
from contextlib import aclosing
from copy import copy, deepcopy
import gc
import json
import sys
from types import SimpleNamespace
from unittest.mock import patch
import weakref

from aiohttp import web
from aiohttp.test_utils import TestServer
from agentscope.agent import ReActConfig
from agentscope.event import TextBlockDeltaEvent
from agentscope.message import UserMsg
from agentscope.tool import Toolkit
from qwenpaw.agents.model_factory import ProviderManager
from qwenpaw.app.agent_context import scoped_session_id
from qwenpaw.config.config import AgentProfileConfig
from qwenpaw.providers.openai_provider import OpenAIProvider
from qwenpaw.runtime.builder import AgentBuilder
from qwenpaw.token_usage.model_wrapper import TokenRecordingModelWrapper

import native_resident_support as native
from aw_resident_test.aw_submission import SubmissionDenied

sys.path.append(str(native.ROOT / "crates/aw-cli/tests/fixtures/agentscope"))
from model_loopback import ModelLoopback


class ResidentModelTests:
    async def start_resident_policy(self):
        await self.enable_policy_reload()
        await native.PLUGIN.AwPlugin._startup({
            **self.middleware.root_config, "ready_path": str(self.root / "ready"),
            "ready_token": "prewarm",
        })

    async def install_model_policy(self, *, on_error="block", report_first=False, budget_ms=5000):
        if not hasattr(self, "document"):
            await self.start_resident_policy()
        doc = deepcopy(self.document)
        step = {"id": "admit", "operation": "check", "provider": "policy",
                "effects": ["observe", "block"], "on_error": on_error}
        doc["spec"]["events"] = {"model.before_request": {
            "enabled": True, "required": True, "budget_ms": budget_ms,
            "steps": [step, dict(step, id="second", effects=["observe"], on_error="report")],
        }}
        if report_first:
            doc["spec"]["events"]["model.before_request"]["steps"].reverse()
        await self.update_policy(doc)

    @property
    def received(self):
        return [row["body_sha256"] for row in self.loopback.received]

    async def make_provider(self, *names):
        self.loopback = ModelLoopback()

        async def receive(request):
            value = await self.loopback.record(request)
            if value["model"] == "retry" and len(self.received) == 1:
                return web.json_response({"error": {"message": "retry"}}, status=500)
            if value["model"] == "primary":
                return web.json_response({"error": {"message": "switch"}}, status=400)
            if value["model"] == "stream" and len(self.received) <= 2:
                # Return a successful HTTP response, then break the SSE stream
                # before the first token. Only the native stream consumer retries.
                response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await response.prepare(request)
                await response.write(b": started\n\n")
                request.transport.close()
                return response
            chunk = {"id": "chatcmpl-fixture", "model": value["model"], "created": 1,
                     "object": "chat.completion.chunk", "choices": [
                         {"index": 0, "delta": {"role": "assistant", "content": "ok"},
                          "finish_reason": "stop"},
                     ]}
            if value["model"] == "backup":
                chunk["usage"] = {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}
            return web.Response(content_type="text/event-stream",
                                text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

        self.denied_requests = []

        async def denied(request):
            self.denied_requests.append(request.path)
            return web.Response(status=400)

        app = web.Application()
        app.router.add_post("/denied/chat/completions", denied)
        app.router.add_post("/v1/chat/completions", receive)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.denied_url = str(server.make_url("/denied"))
        return OpenAIProvider(
            id="local", name="local", base_url=str(server.make_url("/v1")),
            api_key="fixture", is_custom=True, enabled=True,
            models=[{"id": name, "name": name} for name in names],
        )

    async def factory_model(self, primary, *fallback):
        provider = await self.make_provider(primary, *fallback)
        config = AgentProfileConfig(
            id="default", name="probe",
            active_model={"provider_id": "local", "model": primary},
            fallback_models=[{"provider_id": "restricted" if name == "denied" else "local",
                              "model": name} for name in fallback],
            running={"llm_max_retries": 1, "llm_backoff_base": 0.1},
        )
        restricted = provider.model_copy(update={"id": "restricted", "base_url": self.denied_url})
        registry = SimpleNamespace(get_provider={"local": provider, "restricted": restricted}.get)
        with patch.object(ProviderManager, "get_instance", return_value=registry):
            model, _ = AgentBuilder().build_model(config)
        for route in getattr(model, "_models", [model]):
            self.addAsyncCleanup(route._inner._model.client.close)
        return model, config

    async def factory_agent(self, primary, *fallback):
        model, config = await self.factory_model(primary, *fallback)
        return self.make_agent(model, config)

    async def make_model(self):
        provider = await self.make_provider("retry")
        model = provider.get_chat_model_instance("retry")
        model.client.max_retries = 1
        model.max_retries = 0
        self.addAsyncCleanup(model.client.close)
        return model

    def make_agent(self, model, config=None, *, session="session", middleware=None):
        mw = middleware or self.middleware
        agent = native.QwenPawAgent(
            name="probe", system_prompt="reply", model=model,
            toolkit=Toolkit(tools=[]), middlewares=[mw],
            react_config=ReActConfig(interruption_raise_cancelled_error=True),
            agent_config=config or AgentProfileConfig(id="default", name="probe"),
            workspace_dir=self.root, request_context={"session_id": session},
        )
        agent.state.session_id = session
        native.bind_agent(agent)
        return agent

    def sends(self):
        return [json.loads(line) for line in (self.root / "model.jsonl").read_text().splitlines()]

    async def test_model_concurrent_sessions(self):
        await self.install_model_policy()
        model, config = await self.factory_model("allowed")
        owner = self.middleware
        sibling = native.ResidentMiddleware(owner.root_config, owner.evaluate, owner.context)

        async def reply(session, middleware):
            agent = self.make_agent(model, config, session=session, middleware=middleware)
            await agent.reply(UserMsg("user", f"request-{session}"))

        allowed, denied = await asyncio.gather(
            reply("pair-allow", owner), reply("pair-deny", sibling), return_exceptions=True,
        )
        self.assertIsNone(allowed)
        self.assertIsInstance(denied, SubmissionDenied)
        events = self.sends()
        allowed_steps = [e for e in events if e["session_id"] == "pair-allow"]
        self.assertEqual(len(events), 3)
        self.assertEqual(len(allowed_steps), 2)
        self.assertEqual(allowed_steps[0], allowed_steps[1])
        events.remove(allowed_steps[1])
        self.loopback.assert_pair((e["session_id"], e["model_request"]) for e in events)
        self.assertEqual(len(self.received), 1)
        self.assertTrue(owner.scope.closed and sibling.scope.closed)
        await self.rpc("release_instance", instance_id=self.parent)

    async def test_model_callback_faults_and_next_turn(self):
        await self.install_model_policy(report_first=True)
        agent = await self.factory_agent("allowed")
        allow = (0, b"", b"")
        veto = (2, b"", b"")
        for report, block, deliveries in [
            (TimeoutError(), allow, 1), (allow, allow, 1),
            ((0, b"{}", b""), allow, 1), (BrokenPipeError(), allow, 1),
            ((1, b"", b""), allow, 1), (native.SCOPE.ScopeTransportFailure(), allow, 1),
            (TimeoutError(), veto, 0), (allow, TimeoutError(), 0), (allow, allow, 1),
        ]:
            before = len(self.received)
            with patch.object(native.SCOPE.Scope, "invoke_native", side_effect=[report, block]) as invoke:
                if deliveries:
                    await agent.reply(UserMsg("user", "continue"))
                else:
                    with self.assertRaises(SubmissionDenied):
                        await agent.reply(UserMsg("user", "stop"))
            self.assertEqual([call.args[0]["on_error"] for call in invoke.await_args_list],
                             ["report", "block"])
            self.assertEqual(len(self.received) - before, deliveries)
            self.assertTrue(self.middleware.scope.closed)
            self.assertFalse(self.middleware.failed)
        await self.rpc("release_instance", instance_id=self.parent)

    async def test_stalled_report_consumes_the_send_deadline(self):
        await self.install_model_policy(report_first=True, budget_ms=100)
        agent = await self.factory_agent("allowed")
        spawn = asyncio.create_subprocess_exec
        callbacks = []

        async def stall(*args, **kwargs):
            if "--action" in args and args[args.index("--action") + 1] == "invoke":
                callbacks.append(args[args.index("--on-error") + 1])
                return await spawn(sys.executable, "-c", "import time; time.sleep(10)", **kwargs)
            return await spawn(*args, **kwargs)

        start = asyncio.get_running_loop().time()
        with patch.object(asyncio, "create_subprocess_exec", stall):
            with self.assertRaisesRegex(SubmissionDenied, "AW model check failed"):
                await asyncio.wait_for(agent.reply(UserMsg("user", "stall")), 5)
        self.assertGreaterEqual(asyncio.get_running_loop().time() - start, 3.1)
        self.assertEqual(callbacks, ["report"])
        self.assertEqual(self.received, [])
        self.assertTrue(self.middleware.scope.closed)
        self.assertFalse(self.middleware.failed)
        await self.install_model_policy()
        await agent.reply(UserMsg("user", "recover"))
        self.assertEqual(len(self.received), 1)
        await self.rpc("release_instance", instance_id=self.parent)

    async def test_model_factory_early_close_releases_agents(self):
        await self.install_model_policy()
        model, config = await self.factory_model("allowed", "backup")
        owner = self.middleware

        async def partial_reply():
            middleware = native.ResidentMiddleware(owner.root_config, owner.evaluate, owner.context)
            agent = self.make_agent(model, config, middleware=middleware)
            async with aclosing(agent.reply_stream(UserMsg("user", "hello"))) as stream:
                async for event in stream:
                    if isinstance(event, TextBlockDeltaEvent):
                        break
                else:
                    self.fail("expected a streamed text delta")
            await agent.close()
            self.assertTrue(middleware.scope.closed)
            return weakref.ref(agent)

        # Keep the caller and the original fallback chain alive across replies.
        agents = [await partial_reply() for _ in range(3)]
        self.assertEqual(len(self.received), 3)
        self.assertIs(model._active_model, model._models[0])
        async with asyncio.timeout(3):
            while any(ref() is not None for ref in agents):
                await asyncio.sleep(0.02)
                gc.collect()
        await self.rpc("release_instance", instance_id=self.parent)

    async def test_model_factory_after_handled_cancellation(self):
        await self.install_model_policy()
        agent = await self.factory_agent("allowed")
        task = asyncio.current_task()
        task.cancel()
        try:
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.sleep(0)
            await agent.reply(UserMsg("user", "next reply"))
        finally:
            task.uncancel()
        first, second = self.sends()
        self.assertEqual(first, second)
        self.assertEqual(self.received, [first["model_request"]["body_sha256"]])
        await self.rpc("release_instance", instance_id=self.parent)

    async def test_model_factory_stream_retry_and_fallback(self):
        await self.install_model_policy()
        agent = await self.factory_agent("stream", "backup")
        with scoped_session_id("factory"):
            await agent.reply(UserMsg("user", "retry then switch"))
        usage = TokenRecordingModelWrapper.pop_usage_for_session("factory")
        self.assertEqual((usage["model_name"], usage["total_tokens"]), ("backup", 6))
        events = self.sends()
        self.assertEqual(events[::2], events[1::2])
        sends = [event["model_request"] for event in events[::2]]
        self.assertEqual([s["model"] for s in sends], ["stream", "stream", "backup"])
        self.assertEqual([s["attempt"] for s in sends], [1, 2, 3])
        self.assertEqual(len({s["request_id"] for s in sends}), 1)
        self.assertEqual(self.received, [s["body_sha256"] for s in sends])
        self.assertIs(agent.model._active_model, agent.model._models[0])
        await self.rpc("release_instance", instance_id=self.parent)

    async def test_model_factory_stream_denial_and_recovery(self):
        await self.install_model_policy()
        agent = await self.factory_agent("stream", "denied", "backup")
        with self.assertRaises(SubmissionDenied):
            await agent.reply(UserMsg("user", "reject fallback"))
        sends = [event["model_request"] for event in self.sends()]
        self.assertEqual([s["model"] for s in sends], ["stream"] * 4 + ["denied"])
        self.assertEqual(self.denied_requests, [])
        self.assertEqual([s["attempt"] for s in sends], [1, 1, 2, 2, 3])
        self.assertEqual(len({s["request_id"] for s in sends}), 1)
        self.assertEqual(self.received, [sends[0]["body_sha256"], sends[2]["body_sha256"]])
        self.assertIs(agent.model._active_model, agent.model._models[0])
        self.assertTrue(self.middleware.scope.closed)
        await agent.reply(UserMsg("user", "recover"))
        self.assertNotEqual(sends[0]["request_id"], self.sends()[-1]["model_request"]["request_id"])
        self.assertEqual(len(self.received), 3)
        self.assertEqual(self.received[-1], self.sends()[-1]["model_request"]["body_sha256"])
        await self.rpc("release_instance", instance_id=self.parent)

    async def test_model_retry_fallback_and_recovery(self):
        await self.install_model_policy()
        model = await self.make_model()
        agent = self.make_agent(model)
        await agent.reply(UserMsg("user", "test"))
        first, second, third, fourth = self.sends()
        self.assertEqual((first, third), (second, fourth))
        for event in (first, third):
            self.assertEqual(event["native"], {})
            self.assertEqual(event["session_id"], "session")
            self.assertEqual(event["agent"]["adapter"], "qwenpaw")
            self.assertTrue(event["turn_id"])
        self.assertEqual(first["model_request"]["request_id"], third["model_request"]["request_id"])
        self.assertEqual([e["model_request"]["attempt"] for e in (first, third)], [1, 2])
        self.assertEqual(self.received, [e["model_request"]["body_sha256"] for e in (first, third)])
        model.model = "primary"
        fallback = copy(model)
        fallback.model = "denied"
        fallback.client = model.client.with_options(base_url=self.denied_url)
        agent.model_config.fallback_model = fallback
        with self.assertRaises(SubmissionDenied):
            await agent.reply(UserMsg("user", "fallback"))
        attempts = [event["model_request"] for event in self.sends()[4:]]
        self.assertEqual([a["model"] for a in attempts], ["primary", "primary", "denied"])
        self.assertEqual([a["attempt"] for a in attempts], [1, 1, 2])
        self.assertEqual(self.denied_requests, [])
        self.assertEqual(attempts[0]["request_id"], attempts[-1]["request_id"])
        self.assertNotEqual(first["model_request"]["request_id"], attempts[0]["request_id"])
        self.assertEqual(len(self.received), 3)
        self.assertTrue(self.middleware.scope.closed)
        model.model = "denied"
        fallback.model = "allowed"
        fallback.client = model.client
        with self.assertRaises(SubmissionDenied):
            await agent.reply(UserMsg("user", "deny"))
        self.assertEqual(len(self.sends()), 8)
        self.assertEqual(len(self.received), 3)
        model.model = "allowed"
        async for _ in agent.reply_stream(UserMsg("user", "resume")):
            pass
        self.assertEqual(len(self.received), 4)
        self.assertEqual(self.received[-1], self.sends()[-1]["model_request"]["body_sha256"])
        self.assertEqual(len(self.sends()), 10)

        await self.update_policy(self.document)
        model.model = "denied"
        await agent.reply(UserMsg("user", "without model policy"))
        self.assertEqual(len(self.received), 5)
        self.assertEqual(len(self.sends()), 10)
        self.assertNotIn("_call_model", vars(agent))
        await self.rpc("release_instance", instance_id=self.parent)

    async def test_model_failure_action_and_cancellation(self):
        await self.install_model_policy()
        model = await self.make_model()
        model.model = "fault"
        agent = self.make_agent(model)
        with self.assertRaises(SubmissionDenied):
            await agent.reply(UserMsg("user", "stop"))
        self.assertEqual(self.received, [])
        await self.install_model_policy(on_error="report")
        await agent.reply(UserMsg("user", "continue"))
        self.assertEqual(len(self.received), 1)
        model.model = "wait"
        pending = asyncio.create_task(agent.reply(UserMsg("user", "cancel")))
        try:
            async with asyncio.timeout(5):
                while not (self.root / "waiting").exists():
                    await asyncio.sleep(0.01)
        finally:
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertEqual(len(self.received), 1)
        self.assertEqual([e["model_request"]["model"] for e in self.sends()],
                         ["fault", "fault", "fault", "wait"])
        self.assertNotIn("_call_model", vars(agent))
        self.assertTrue(self.middleware.scope.closed)
        await self.rpc("release_instance", instance_id=self.parent)
