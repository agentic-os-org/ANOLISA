"""AgentScope lifecycle contracts against the pinned public SDK."""

from __future__ import annotations
import asyncio
import errno
import io
import json
from contextlib import redirect_stderr
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from agentscope.agent import Agent
from agentscope.message import TextBlock, ToolCallBlock, ToolResultState
from agentscope.tool import ToolResponse


from middleware_support import MODULE, MiddlewareFixture


class LifecycleTests(MiddlewareFixture):
    async def test_compaction_skips_empty_splits_and_preserves_native_failure_handling(self) -> None:
        from agentscope.agent import InjectionConfig
        from agentscope.formatter import OpenAIChatFormatter
        from agentscope.message import UserMsg
        from agentscope.model import ChatModelBase
        from agentscope.state import AgentState
        from agentscope.tool import Toolkit
        import aw_submission

        calls = []

        class Model(ChatModelBase):
            pressure = False

            async def __call__(self, *args, **kwargs):
                raise AssertionError("unexpected model request")

            async def count_tokens(self, *args, **kwargs):
                # First pressure check crosses the threshold. Small subsequent
                # counts force an empty split and a retry with zero reserve.
                if self.pressure:
                    self.pressure = False
                    return self.context_size
                return 1

            async def generate_structured_output(self, **kwargs):
                calls.append("summary")
                return SimpleNamespace(finished_reason=None, content={"summary": "done"})

        model = Model(None, "fixture", Model.Parameters(), stream=False)
        model.formatter = OpenAIChatFormatter()
        agent = aw_submission.AwSubmissionAgent(
            name="fixture", system_prompt="fixture", model=model, toolkit=Toolkit(),
            state=AgentState(session_id="session"), aw_config={"hooks": []},
            injection_config=InjectionConfig(inject_runtime_state=False),
        )
        agent.context_config.summary_template = "{summary}"
        agent.state.context.append(UserMsg("user", "private"))
        scope = SimpleNamespace(config={"hooks": [{"event": "compact.before"}]}, execution=None)

        async def observe(_scope, _hooks, report):
            self.assertNotIn("private", json.dumps(report))
            self.assertNotIn("turn_id", report)
            calls.append(report["compaction"]["trigger"])
            raise TimeoutError

        with (
            patch.object(aw_submission, "open_turn_scope", AsyncMock(return_value=scope)) as opened,
            patch.object(aw_submission, "close_turn_scope", AsyncMock()) as closed,
            patch.object(aw_submission, "_observe", observe),
        ):
            await agent.compress_context()
            opened.assert_not_awaited()
            model.pressure = True
            await agent.compress_context()
            opened.assert_not_awaited()
            self.assertEqual(calls, ["summary"])
            calls.clear()
            agent.state.context.append(UserMsg("user", "private"))
            agent._aw_config = scope.config
            model.pressure = True
            with self.assertLogs(level="WARNING"):
                await agent.compress_context()
            self.assertEqual(calls, ["unknown", "summary"])
            self.assertEqual(agent.state.summary, "done")
            closed.assert_awaited_once_with(scope)

    async def test_compaction_context_is_opt_in_and_never_truncated(self) -> None:
        from agentscope.message import UserMsg
        import aw_submission

        agent = SimpleNamespace(state=SimpleNamespace(session_id="session", reply_id="turn"))
        hook = {"event": "compact.before"}
        scope = SimpleNamespace(config={"hooks": [hook]})
        owner = {"id": "admission", "scope": scope}
        selected = UserMsg("user", "selected")
        notify = aw_submission.AwSubmissionAgent._observe_compaction
        with patch.object(aw_submission, "_observe", AsyncMock()) as deliver:
            await notify(agent, owner, [selected])
            self.assertNotIn("compaction_context", deliver.await_args.args[2])
            hook["include_compaction_context"] = True
            await notify(agent, owner, [selected])
            report = deliver.await_args.args[2]
            self.assertEqual(report["turn_id"], "turn")
            self.assertEqual(report["compaction_context"], {
                "scope": "selected", "messages": [selected.model_dump()],
            })
            invalid = SimpleNamespace(model_dump=lambda **_: {"score": float("inf")})
            for extra in ([UserMsg("user", "x" * 262144)], [selected] * 4096, [object()], [invalid]):
                await notify(agent, owner, [selected, *extra])
                self.assertNotIn("compaction_context", deliver.await_args.args[2])
            self.assertEqual(deliver.await_count, 6)

    async def test_selected_context_budget_uses_compact_utf8(self) -> None:
        from agentscope.message import UserMsg
        from aw_submission import _selected_context

        selected = UserMsg("user", "x")
        context = {"scope": "selected", "messages": [selected.model_dump()]}
        size = len(json.dumps(context, ensure_ascii=False, separators=(",", ":")).encode())
        budget = 256 * 1024 - size + 1
        for char in ("x", "界"):
            count, extra = divmod(budget, len(char.encode()))
            text = char * count + "x" * extra
            selected.content[0].text = text
            self.assertEqual(_selected_context([selected])["messages"], [selected.model_dump()])
            selected.content[0].text += "x"
            self.assertIsNone(_selected_context([selected]))

    async def test_checked_input_reaches_the_native_tool_once(self) -> None:
        seen = []
        class Probe(MODULE.AwToolMiddleware):
            async def _invoke(self, payload):
                return 0, b'{"aw_updated_input":{"command":"checked","timeout":7}}', b""
            async def _close_event(self, payload):
                pass
        async def tool(tool_call):
            seen.append(json.loads(tool_call.input))
            yield ToolResponse(content=[TextBlock(text="done")])
        middleware = Probe({}, {"event":"tool.before","step":"last","on_error":"block","budget_ms":1000}, last_before=True)
        invocation = MODULE.AwInvocationMiddleware()
        agent = SimpleNamespace(_acting_middlewares=[invocation, middleware], _acting_impl=tool, state=SimpleNamespace(session_id="session"))
        result = [item async for item in Agent._acting(agent, ToolCallBlock(id="call", name="bash", input='{"command":"original","timeout":7}'))]
        self.assertEqual(seen, [{"command":"checked","timeout":7}])
        self.assertEqual(len(result), 1)

    async def test_finalization_drains_every_phase_before_repropagating_cancellation(self) -> None:
        original = ToolResponse(content=[TextBlock(text="original")])
        for phase in ["tool.before", "tool.after"]:
            for cancellations in [1, 2]:
                with self.subTest(phase=phase, cancellations=cancellations):
                    entered, release = asyncio.Event(), asyncio.Event()
                    closed = []

                    class Probe(MODULE.AwToolMiddleware):
                        async def _transport(
                            self, payload: Any, *, deadline: float, close_event: bool = False
                        ) -> Any:
                            if close_event:
                                if self.hook["event"] == phase:
                                    entered.set()
                                    await release.wait()
                                closed.append(self.hook["event"])
                            return 0, b"", b""

                    middleware = [
                        Probe({}, {"event": event, "step": "observe", "on_error": "report"})
                        for event in ["tool.after", "tool.before"]
                    ]
                    task = asyncio.create_task(self.execute(middleware, original))
                    try:
                        await asyncio.wait_for(entered.wait(), 1)
                        for number in range(cancellations):
                            task.cancel("finalization interrupted " + str(number))
                            await asyncio.sleep(0)
                        self.assertFalse(task.done(), "cancellation abandoned phase cleanup")
                        release.set()
                        with self.assertRaises(asyncio.CancelledError) as interrupted:
                            await asyncio.wait_for(task, 1)
                        self.assertEqual(
                            interrupted.exception.args, ("finalization interrupted 0",)
                        )
                        self.assertEqual(closed, ["tool.before", "tool.after"])
                        self.assertEqual(self.executed, ["call"])
                    finally:
                        release.set()
                        if not task.done():
                            task.cancel()
                        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)


    async def test_close_deadline_includes_pending_subprocess_creation(self) -> None:
        stopped = asyncio.Event()

        async def pending_spawn(*args: Any, **kwargs: Any) -> Any:
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        middleware = MODULE.AwToolMiddleware(
            {"executable": "aw", "binding": "binding"},
            {"event": "tool.after", "step": "close", "on_error": "report", "budget_ms": 1000},
        )
        diagnostic = io.StringIO()
        with (
            patch.object(MODULE.asyncio, "create_subprocess_exec", side_effect=pending_spawn),
            redirect_stderr(diagnostic),
        ):
            await asyncio.wait_for(middleware._close_event({}), 4)
        self.assertTrue(stopped.is_set())
        self.assertIn("event_cleanup_failed", diagnostic.getvalue())


    async def test_cancelled_before_close_remains_owned_by_invocation(self) -> None:
        middleware = MODULE.AwToolMiddleware(
            {},
            {"event": "tool.before", "step": "last", "on_error": "report"},
            last_before=True,
        )
        with (
            patch.object(
                middleware,
                "_transport",
                side_effect=[(0, b"", b""), asyncio.CancelledError(), (0, b"", b"")],
            ) as transport,
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.execute(middleware, ToolResponse(content=[TextBlock(text="done")]))
        self.assertEqual(self.executed, [])
        self.assertEqual(transport.await_count, 3)
        self.assertEqual(transport.call_args_list[1].args, transport.call_args_list[2].args)
        for call in transport.call_args_list[1:]:
            self.assertEqual(set(call.kwargs), {"deadline", "close_event"})
            self.assertTrue(call.kwargs["close_event"])
        self.assertGreaterEqual(
            transport.call_args_list[2].kwargs["deadline"],
            transport.call_args_list[1].kwargs["deadline"],
        )
        with self.assertRaises(LookupError):
            MODULE._pending_closes.get()


    async def test_cancellation_closes_the_same_correlation_before_propagating(self) -> None:
        for event in ["tool.before", "tool.after"]:
            for failure in [asyncio.CancelledError, TimeoutError]:
                with self.subTest(event=event, failure=failure):
                    child = SimpleNamespace(
                        pid=1234,
                        returncode=None,
                        communicate=AsyncMock(side_effect=failure()),
                        wait=AsyncMock(return_value=-9),
                    )
                    cleanup = SimpleNamespace(
                        returncode=0, communicate=AsyncMock(return_value=(b"", b""))
                    )
                    middleware = MODULE.AwToolMiddleware(
                        {"executable": "aw", "binding": "binding"},
                        {"event": event, "step": "first", "on_error": "report", "budget_ms": 1000},
                    )
                    payload = {
                        "event": event,
                        "invocation_id": "invocation",
                        "session_id": "session",
                    }

                    async def invoke() -> Any:
                        await middleware._invoke(payload)
                        yield  # Keep the SDK's async-generator contract.

                    with (
                        patch.object(
                            MODULE.asyncio,
                            "create_subprocess_exec",
                            side_effect=[child, cleanup],
                        ) as spawn,
                        patch.object(MODULE.os, "killpg") as kill,
                        self.assertRaises(failure),
                    ):
                        async for _ in MODULE.AwInvocationMiddleware().on_acting(None, {}, invoke):
                            self.fail("interrupted callback yielded a result")
                    self.assertEqual(spawn.await_count, 2)
                    self.assertNotIn("--close-event", spawn.call_args_list[0].args)
                    self.assertEqual(spawn.call_args_list[1].args[-2:], ("--close-event", "true"))
                    self.assertEqual(child.communicate.call_args, cleanup.communicate.call_args)
                    self.assertEqual(json.loads(cleanup.communicate.call_args.args[0]), payload)
                    kill.assert_called_once_with(child.pid, MODULE.signal.SIGKILL)
                    child.wait.assert_awaited_once()
                    with self.assertRaises(LookupError):
                        MODULE._pending_closes.get()


    async def test_report_spawn_failure_leaves_later_steps_runnable(self) -> None:
        original = ToolResponse(content=[TextBlock(text="original")])
        replacement = original.model_dump(mode="json")
        replacement["content"][0]["text"] = "compact"
        for event in ["tool.before", "tool.after"]:
            with self.subTest(event=event):
                hooks = [
                    {
                        "event": event,
                        "step": step,
                        "on_error": "report" if step == "broken" else "block",
                        "budget_ms": 1000,
                        "replace_result": step == "healthy" and event == "tool.after",
                    }
                    for step in ["broken", "healthy"]
                ]
                if event == "tool.after":
                    hooks.reverse()
                middlewares = [
                    MODULE.AwToolMiddleware({"executable": "aw", "binding": "binding"}, hook)
                    for hook in hooks
                ]
                healthy = SimpleNamespace(
                    returncode=2 if event == "tool.before" else 0,
                    communicate=AsyncMock(
                        return_value=(json.dumps({"aw_replacement": replacement}).encode(), b"")
                    ),
                )
                cleanup = SimpleNamespace(
                    returncode=0, communicate=AsyncMock(return_value=(b"", b""))
                )
                diagnostic = io.StringIO()
                with (
                    patch.object(
                        MODULE.asyncio,
                        "create_subprocess_exec",
                        side_effect=[
                            OSError(errno.EMFILE, "fixture spawn failure"),
                            healthy,
                            cleanup,
                        ],
                    ) as spawn,
                    patch.object(MODULE.os, "killpg") as kill,
                    redirect_stderr(diagnostic),
                ):
                    result = await self.execute(middlewares, original)
                self.assertEqual(spawn.await_count, 3)
                self.assertTrue(
                    all("--close-event" not in call.args for call in spawn.call_args_list[:2])
                )
                self.assertEqual(spawn.call_args_list[2].args[-2:], ("--close-event", "true"))
                self.assertEqual(healthy.communicate.call_args, cleanup.communicate.call_args)
                kill.assert_not_called()
                self.assertIn("failed: OSError", diagnostic.getvalue())
                if event == "tool.before":
                    self.assertEqual(self.executed, [])
                    self.assertEqual(result[0].state, ToolResultState.DENIED)
                else:
                    self.assertEqual(self.executed, ["call"])
                    self.assertEqual(result[-1].model_dump(mode="json"), replacement)


    async def test_deferred_close_preserves_cancellation_from_the_remaining_chain(self) -> None:
        async def abort(tool_call: Any) -> Any:
            raise asyncio.CancelledError()
            yield  # Keep the SDK's async-generator contract.

        hook = {"event": "tool.before", "on_error": "report", "budget_ms": 1000}
        agent = SimpleNamespace(
            _acting_middlewares=[
                MODULE.AwInvocationMiddleware(),
                *[
                    MODULE.AwToolMiddleware(
                        {"executable": "aw", "binding": "binding"}, {**hook, "step": step}
                    )
                    for step in ["broken", "healthy"]
                ],
            ],
            _acting_impl=abort,
            state=SimpleNamespace(session_id="session"),
        )
        healthy = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
        cleanup = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
        with (
            patch.object(
                MODULE.asyncio,
                "create_subprocess_exec",
                side_effect=[OSError(errno.EMFILE, "fixture spawn failure"), healthy, cleanup],
            ) as spawn,
            redirect_stderr(io.StringIO()),
            self.assertRaises(asyncio.CancelledError),
        ):
            async for _ in Agent._acting(agent, ToolCallBlock(id="call", name="tool", input="{}")):
                self.fail("cancelled tool yielded a response")
        self.assertEqual(spawn.await_count, 3)
        self.assertEqual(spawn.call_args_list[2].args[-2:], ("--close-event", "true"))
        self.assertEqual(healthy.communicate.call_args, cleanup.communicate.call_args)

