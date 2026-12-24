"""Single-use permission and dispatch checks for the AgentScope 2.0.6 factory."""

import asyncio
import json
from contextlib import aclosing, asynccontextmanager
from contextvars import ContextVar
from importlib.metadata import version
from pathlib import Path

from agentscope.agent import Agent
from agentscope.event import (
    ConfirmResult,
    RequireUserConfirmEvent,
    UserConfirmResultEvent,
)
from agentscope.message import Msg, TextBlock, ToolCallBlock, ToolResultState
from agentscope.model import OpenAIChatModel
from agentscope.middleware import MiddlewareBase
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.skill import SkillLoaderBase
from agentscope.tool import ToolBase, ToolGroup, Toolkit, ToolResponse

from aw_sdk._agentscope_reply import (
    model_calls,
    owned_reply_stream,
    park_calls,
    require_open_reply,
    resume_calls,
    tool_arguments,
)
from aw_sdk.client import Instance
from aw_sdk.deployment import load_descriptor
from aw_sdk.transport import AwError

_PROFILE = {
    "adapter": "agentscope",
    "version": "factory-approvals/2.0.6",
    "entrypoint": "factory",
}
_EVENTS = ("permission.request", "tool.before")


def _selected(hook, name):
    names = {"*", name, "native:agentscope:*", f"native:agentscope:{name}"}
    return all(names.intersection(hook[key]) for key in ("event_tools", "step_tools"))


def _require_raw_model(model):
    # The pinned Chat Completions parser passes function.arguments directly
    # into ToolCallBlock.input. Object-based parsers may already have rounded it.
    if type(model) is not OpenAIChatModel or model.stream is not False:
        raise AwError("agentscope_approval_model_unsupported")


class _Approvals(MiddlewareBase):
    def __init__(self, tool_cwd):
        self.tool_cwd = tool_cwd
        self.instance = None
        self.task = None
        self.reply_task = None
        self.allowed = {}
        self.dispatched = set()
        self.model_calls = {}
        self.parked = None
        self.confirmed = ContextVar("agentscope_aw_confirmed", default=None)

    def hooks(self, event):
        return [hook for hook in self.task.routes["hooks"] if hook["event"] == event]

    def selected(self, event, name):
        return any(_selected(hook, name) for hook in self.hooks(event))

    async def on_model_call(self, agent, input_kwargs, next_handler):
        await require_open_reply(self.reply_task)
        self.model_calls.clear()
        _require_raw_model(input_kwargs["current_model"])
        response = await next_handler()
        self.model_calls = model_calls(
            block for block in response.content if isinstance(block, ToolCallBlock)
        )
        return response

    async def snapshot(self, agent, call):
        if self.model_calls.get(call.id) != (call.name, call.input):
            raise ValueError("tool arguments differ from the current model response")
        groups = agent.state.tool_context.activated_groups
        # Toolkit resolves the name again at dispatch. A live inventory could
        # suspend there and substitute a different tool after the final check.
        for group in agent.toolkit.tool_groups:
            if group.name in ["basic", *groups] and (
                type(group) is not ToolGroup
                or group.mcps
                or any(
                    isinstance(skill, SkillLoaderBase)
                    for skill in group.skills_or_loaders
                )
            ):
                raise ValueError("tool dispatch requires a static local inventory")
        tool = await agent.toolkit.check_tool_available(call.name, groups)
        if (
            tool.is_external_tool
            or tool.is_mcp
            or tool.is_state_injected
            or type(tool).__call__ is not ToolBase.__call__
            or getattr(tool, "_middlewares", [])
        ):
            raise ValueError("tool has an unverified dispatch path")
        cwd = self.tool_cwd(tool)
        if cwd is not None:
            path = Path(cwd)
            if not path.is_absolute() or not path.is_dir():
                raise ValueError("unknown tool working directory")
            cwd = str(path.resolve(strict=True))
        return (
            agent.state.session_id,
            agent.state.reply_id,
            call.id,
            call.name,
            call.input,
            cwd,
            tool,
        )

    @staticmethod
    def same(first, second):
        return first[:-1] == second[:-1] and first[-1] is second[-1]

    async def decide(self, agent, call, event):
        try:
            snapshot = await self.snapshot(agent, call)
            session, _, call_id, name, raw, cwd, _ = snapshot
            payload = {
                "event": event,
                "session_id": session,
                "invocation_id": call_id,
                "tool_call": {"id": call_id, "name": name, "input": raw},
                "effective_input": tool_arguments(raw),
                "raw_input_json": raw,
                "cwd": cwd,
            }
            for hook in self.hooks(event):
                code, _, _ = await self.task.invoke_native(hook, payload)
                if code:
                    return None
            await self.task.watch.validate()
            if self.same(snapshot, await self.snapshot(agent, call)):
                return snapshot
        except (ValueError, TypeError, OSError, KeyError, RecursionError):
            # No verifiable native snapshot: never display or dispatch a repaired call.
            pass
        return None

    @staticmethod
    def awaiting(agent, call):
        siblings = agent.state.context[-1].get_content_blocks("tool_call")
        matches = [other for other in siblings if other.id == call.id]
        return (
            len(matches) == 1
            and matches[0].state == "asking"
            and (matches[0].name, matches[0].input) == (call.name, call.input)
        )

    def brokered_batch(self, agent):
        pending = agent.state.get_awaiting_tool_calls(agent.name)
        # A mixed batch stays parked until the application resumes its own
        # calls. Closing the public stream must never dispatch a sibling.
        if all(
            c.state == "asking" and self.selected("permission.request", c.name) for c in pending
        ):
            return pending
        return []

    async def on_reply(self, agent, input_kwargs, next_handler):
        if self.reply_task is not None:
            raise AwError("agentscope_reply_in_progress")
        inputs = input_kwargs["inputs"]
        self.model_calls = resume_calls(agent, inputs, self.parked)
        self.parked = None
        self.reply_task = asyncio.current_task()
        try:
            self.task = await self.instance.task()
            await self.task.watch_scope()
            if isinstance(inputs, UserConfirmResultEvent):
                # AgentScope accepts caller edits and persistent rules when resuming.
                # Only our own single-use results may resume a selected native call.
                pending = {c.id: c.name for c in agent.state.get_awaiting_tool_calls(agent.name)}
                for result in inputs.confirm_results:
                    call = result.tool_call
                    if result.confirmed and any(
                        self.selected("permission.request", name)
                        for name in (pending.get(call.id), call.name)
                        if name
                    ):
                        raise AwError("agentscope_foreign_confirmation")
            while True:
                seen = set()
                stream = next_handler(inputs=inputs)
                async with aclosing(stream):
                    async for item in stream:
                        if isinstance(item, RequireUserConfirmEvent):
                            unhandled = []
                            for call in item.tool_calls:
                                if not self.selected("permission.request", call.name):
                                    unhandled.append(call)
                                elif (
                                    call.id in seen
                                    or item.reply_id != agent.state.reply_id
                                    or not self.awaiting(agent, call)
                                ):
                                    raise AwError("agentscope_ambiguous_confirmation")
                                seen.add(call.id)
                            if unhandled:
                                yield item.model_copy(update={"tool_calls": unhandled})
                        elif not (isinstance(item, Msg) and self.brokered_batch(agent)):
                            yield item
                pending = self.brokered_batch(agent)
                if not pending:
                    return
                answers = []
                for call in pending:
                    if not self.awaiting(agent, call):
                        raise AwError("agentscope_ambiguous_confirmation")
                    frozen = call.model_copy(deep=True)
                    snapshot = await self.decide(agent, frozen, "permission.request")
                    if snapshot:
                        self.allowed[call.id] = snapshot
                    answers.append(ConfirmResult(tool_call=frozen, confirmed=bool(snapshot)))
                for answer in answers:
                    if answer.confirmed and not self.awaiting(agent, answer.tool_call):
                        answer.confirmed = False
                        self.allowed.pop(answer.tool_call.id, None)
                inputs = UserConfirmResultEvent(
                    reply_id=agent.state.reply_id, confirm_results=answers
                )
        finally:
            try:
                if self.task:
                    await self.task.close()
                self.parked = park_calls(agent, self.model_calls)
            finally:
                self.task = None
                self.allowed.clear()
                self.dispatched.clear()
                self.model_calls.clear()
                self.reply_task = None

    async def on_check_permission(self, agent, input_kwargs, next_handler):
        decision = await next_handler()
        call = input_kwargs["tool_call"]
        self.confirmed.set(None)
        if decision.behavior != PermissionBehavior.ALLOW:
            return decision
        if call.state == "allowed" and self.selected("permission.request", call.name):
            snapshot = self.allowed.pop(call.id, None)
            if snapshot is None:
                return PermissionDecision(
                    behavior=PermissionBehavior.DENY,
                    message="Missing single-use confirmation",
                )
            self.confirmed.set(snapshot)
        if input_kwargs["tool"].is_external_tool and self.selected(
            "tool.before", call.name
        ):
            return PermissionDecision(
                behavior=PermissionBehavior.DENY,
                message="External dispatch has no local tool check",
            )
        return decision

    async def on_acting(self, agent, input_kwargs, next_handler):
        await require_open_reply(self.reply_task)
        call = input_kwargs["tool_call"]
        expected = self.confirmed.get()
        self.confirmed.set(None)
        before = self.selected("tool.before", call.name)
        if expected or before:
            key = (agent.state.reply_id, call.id)
            accepted = key not in self.dispatched
            self.dispatched.add(key)
            if accepted and before:
                current = await self.decide(agent, call, "tool.before")
                accepted = current is not None and (
                    expected is None or self.same(expected, current)
                )
            elif accepted:
                await self.task.watch.validate()
                accepted = self.same(expected, await self.snapshot(agent, call))
            if not accepted:
                yield ToolResponse(
                    id=call.id,
                    state=ToolResultState.DENIED,
                    content=[TextBlock(text="Tool call denied by AW")],
                )
                return
            call = call.model_copy(deep=True)
        async for item in next_handler(tool_call=call):
            yield item


class _ApprovalAgent(Agent):
    def reply_stream(self, inputs=None, structured_schema=None, yield_final_msg=False):
        native = super().reply_stream(inputs, structured_schema, yield_final_msg)
        return owned_reply_stream(native, self)


@asynccontextmanager
async def approval_agent(
    *,
    config_file,
    descriptor_file,
    on_approval_requested,
    tool_cwd,
    middlewares=(),
    **agent_options,
):
    """Build and admit one Agent. tool_cwd reads the actual local tool's directory
    or returns None for a directory-independent tool; raise for an unknown tool.
    """
    config = load_descriptor(
        config_file,
        descriptor_file,
        _PROFILE,
        None,
        requires_service=True,
        include_configuration=True,
    )
    if config["availability"] == "native_fallback" and config.get("tool_policy") is not None:
        # Expanded short policies are JSON. This approval-only profile cannot
        # subscribe to a post-tool result, so it needs no attachment in that case.
        try:
            events = json.loads(config["configuration"])["spec"]["events"]
        except (ValueError, KeyError, TypeError):
            events = None
        if events is not None and not any(events.get(event, {}).get("enabled") for event in _EVENTS):
            yield Agent(middlewares=list(middlewares), **agent_options)
            return
    if (
        version("agentscope") != "2.0.6"
        or type(agent_options.get("toolkit")) is not Toolkit
    ):
        raise AwError("agentscope_approval_factory_unsupported")
    if any(
        m.is_implemented(hook)
        for m in middlewares
        for hook in ("on_acting", "on_reply", "on_model_call")
    ):
        raise AwError("agentscope_approval_dispatch_must_be_owned")
    if not callable(tool_cwd):
        raise AwError("agentscope_tool_cwd_required")
    bridge = _Approvals(tool_cwd)
    agent = _ApprovalAgent(middlewares=[bridge, *middlewares], **agent_options)
    _require_raw_model(agent.model)
    if agent.model_config.fallback_model is not None:
        _require_raw_model(agent.model_config.fallback_model)
    instance = Instance(
        endpoint=config["endpoint"],
        target=config["target"],
        availability="required",
        # Registration waits for Provider discovery and configuration validation.
        timeout_ms=5000,
        capabilities={
            **_PROFILE,
            "events": {e: ["observe", "block", "ask"] for e in _EVENTS},
            "post_permission": False,
        },
        install=lambda routes: set(routes["events"]).issubset(_EVENTS),
        on_approval_requested=on_approval_requested,
        config=config["configuration"],
    )
    bridge.instance = instance
    try:
        async with asyncio.timeout(10):
            while not await instance.connect():
                await asyncio.sleep(0.04)
        yield agent
    finally:
        bridge.parked = None
        await instance.close()
