"""Single dispatcher for the pinned application-owned QwenPaw Toolkit."""

import asyncio
from contextlib import aclosing, ExitStack
from functools import wraps
from importlib.metadata import version
import json
import logging
from pathlib import Path

from agentscope.agent import Agent
from agentscope.message import TextBlock, ToolCallBlock, ToolResultState
from agentscope.middleware import MiddlewareBase
from agentscope.model import ChatResponse, OpenAIChatModel
from agentscope.tool import ToolBase, Toolkit, ToolResponse
from agentscope.tool._toolkit import _json_loads_with_repair
from aw_sdk import Admission, AwError, Instance
from aw_sdk._agentscope_reply import (
    model_calls,
    owned_reply_stream,
    park_calls,
    require_open_reply,
    resume_calls,
    tool_arguments,
)
from aw_sdk.configuration import load_configuration
from qwenpaw.agents.react_agent import QwenPawAgent
from qwenpaw.drivers.adapters.agentscope_tool import DriverCapabilityTool
from qwenpaw.tool_calls import ToolCoordinatorMiddleware

from . import _driver_approval as driver
from ._native.plugin import enforces_tool, tool_event
from ._native.sdk import close_plugin, unavailable_tool

PROFILE = {
    "adapter": "qwenpaw",
    "entrypoint": "app-tool-approvals",
    "version": "2.2.2.post1/agentscope-2.0.10",
}
EVENTS = {
    "tool.before": ["observe", "block", "ask"],
    "permission.request": ["observe", "block", "ask"],
}


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def active_tools(agent, name):
    if type(agent.toolkit) is not Toolkit or any(
        group.mcps or group.skills_or_loaders for group in agent.toolkit.tool_groups
    ):
        raise AwError("qwenpaw_static_toolkit_required")
    groups = {"basic", *agent.state.tool_context.activated_groups}
    return [
        tool
        for group in agent.toolkit.tool_groups
        if group.name in groups
        for tool in group.tools
        if tool.name == name
    ]


class Call:
    def __init__(self, middleware, agent, call, name, raw):
        self.middleware, self.task, self.agent, self.call = (
            middleware,
            middleware.task,
            agent,
            call,
        )
        self.name, self.identifier, self.raw = name, call.id, raw
        self.actor = driver.actor(agent._request_context)
        self.owner_agent_id = agent._request_context.get("root_agent_id") or self.actor.agent_id
        self.tool = self.lookup()
        self.prompted = False
        try:
            self.arguments = tool_arguments(raw)
        except ValueError as error:
            raise AwError("qwenpaw_approval_input_not_lossless") from error
        self.cwd = self.directory()
        self.verify()

    def lookup(self):
        # With fixed local groups the pinned Toolkit resolves, reparses and calls
        # the selected object without suspending between these operations.
        tools = active_tools(self.agent, self.name)
        if len(tools) != 1 or tools[0].is_state_injected or tools[0].is_external_tool:
            raise AwError("qwenpaw_local_tool_required")
        tool = tools[0]
        if isinstance(tool, DriverCapabilityTool):
            if type(tool) is not DriverCapabilityTool:
                raise AwError("qwenpaw_driver_tool_unsupported")
        elif type(tool).__call__ is not ToolBase.__call__ or getattr(tool, "_middlewares", []):
            raise AwError("qwenpaw_tool_dispatch_unsupported")
        return tool

    def directory(self):
        value = self.middleware.tool_cwd(self.tool, json.loads(self.raw))
        if value is None:
            return None
        path = Path(value)
        if not path.is_absolute() or not path.is_dir():
            raise AwError("qwenpaw_effective_cwd_required")
        return str(path.resolve(strict=True))

    def check_arguments(self, arguments):
        if encode(arguments) != encode(self.arguments):
            raise AwError("qwenpaw_effective_arguments_changed")

    def verify(self):
        agent = self.agent
        if (
            self.middleware.task is not self.task
            or self.task.closed
            or self.task.fallback
            or agent.state.session_id != self.actor.session_id
            or driver.actor(agent._request_context) != self.actor
            or self.call.id != self.identifier
            or self.call.name != self.name
            or self.call.input != self.raw
            or self.lookup() is not self.tool
            or self.directory() != self.cwd
            or agent._acting_middlewares[-1] is not self.middleware
            or getattr(agent._acting_impl, "__func__", None) is not Agent._acting_impl
            or getattr(agent.toolkit.call_tool, "__func__", None) is not Toolkit.call_tool
        ):
            raise AwError("qwenpaw_approval_snapshot_changed")
        self.check_arguments(_json_loads_with_repair(self.raw, self.tool.input_schema))
        if type(self.tool) is DriverCapabilityTool:
            context = self.tool._request_context
            if driver.actor(context) != self.actor or context.get("tool_call_id") not in (
                None,
                "",
                self.identifier,
            ):
                raise AwError("qwenpaw_driver_requester_changed")


class Middleware(MiddlewareBase):
    def __init__(self, plugin):
        self.instance, self.tool_cwd = plugin.instance, plugin.tool_cwd
        self.admission = None
        self.calls = {}
        self.parked = None
        self.reply_task = None

    @property
    def task(self):
        return self.admission.task if self.admission else None

    async def evaluate(self, event, agent, block, approval=None, **fields):
        if approval:
            approval.verify()
            arguments = approval.raw
            fields.update(raw_input_json=arguments, cwd=approval.cwd)
        else:
            # Service needs valid JSON even before it can filter ordinary callbacks.
            tool = await agent.toolkit.check_tool_available(
                block.name, agent.state.tool_context.activated_groups
            )
            arguments = json.dumps(_json_loads_with_repair(block.input, tool.input_schema))
        payload = {
            "event": event,
            "session_id": agent.state.session_id,
            "tool_call": {"id": block.id, "name": block.name, "input": arguments},
            **fields,
        }
        for hook in self.task.routes["hooks"]:
            if hook["event"] == event:
                try:
                    code, output, _ = await self.task.invoke_native(hook, payload)
                except Exception as error:
                    logging.getLogger(__name__).warning("AW approval unavailable error=%s", type(error).__name__)
                    if event == "permission.request":
                        return False
                    return not any(
                        h["event"] == event and enforces_tool(h, block.name)
                        for h in self.task.routes["hooks"]
                    )
                if approval:
                    approval.verify()
                if event == "tool.before" and not enforces_tool(hook, block.name):
                    continue
                if code == 2:
                    return False
                if code or output:
                    logging.getLogger(__name__).warning("AW approval response invalid")
                    return False
        return True

    async def on_reply(self, agent, input_kwargs, next_handler):
        if (
            self.reply_task is not None
            or type(agent) is not QwenPawAgent
            or agent._acting_middlewares[-1:] != [self]
            or any(type(m) is not ToolCoordinatorMiddleware for m in agent._acting_middlewares[:-1])
            or any(t.is_external_tool for g in agent.toolkit.tool_groups for t in g.tools)
        ):
            raise AwError("qwenpaw_approval_agent_unsupported")
        self.require_model(agent, agent.model)
        if agent.model_config.fallback_model is not None:
            self.require_model(agent, agent.model_config.fallback_model)
        self.calls = resume_calls(agent, input_kwargs["inputs"], self.parked)
        self.parked = None
        self.reply_task = asyncio.current_task()
        try:
            self.admission = Admission(self.instance, events=list(EVENTS))
            async with aclosing(next_handler(**input_kwargs)) as stream:
                async for item in stream:
                    yield item
        finally:
            try:
                if self.admission:
                    await self.admission.close(attachment=True)
                self.parked = park_calls(agent, self.calls)
            finally:
                self.calls.clear()
                self.admission = None
                self.reply_task = None

    def require_model(self, agent, model):
        if type(model) is not OpenAIChatModel or agent._model_call_middlewares != [self]:
            raise AwError("qwenpaw_approval_model_unsupported")

    def remember_calls(self, response):
        # The pinned Chat Completions parser retains function.arguments. For
        # streams its final response joins those strings without parsing JSON.
        self.calls = model_calls(
            block for block in response.content if isinstance(block, ToolCallBlock)
        )

    async def on_model_call(self, agent, input_kwargs, next_handler):
        await require_open_reply(self.reply_task)
        self.calls.clear()
        self.require_model(agent, input_kwargs["current_model"])
        response = await next_handler()
        if isinstance(response, ChatResponse):
            self.remember_calls(response)
            return response

        async def stream():
            async with aclosing(response):
                async for chunk in response:
                    if chunk.is_last:
                        self.remember_calls(chunk)
                    yield chunk

        return stream()

    async def on_reasoning(self, agent, input_kwargs, next_handler):
        # Calls not consumed in a previous round cannot authorize this round.
        self.calls.clear()
        async with aclosing(next_handler(**input_kwargs)) as stream:
            async for item in stream:
                yield item

    async def on_acting(self, agent, input_kwargs, next_handler):
        await require_open_reply(self.reply_task)
        block = input_kwargs["tool_call"]
        identifier = block.id
        snapshot = self.calls.pop(identifier, None)
        try:
            await self.admission.prepare_attached()
        except Exception as error:
            logging.getLogger(__name__).warning("AW approval admission failed error=%s", type(error).__name__)
            yield unavailable_tool(identifier)
            return
        task = self.task
        hooks = task.routes["hooks"]
        before = tool_event(hooks, "tool.before", block.name)
        permission = any(h["step"] == "$aw.permission" and enforces_tool(h, block.name) for h in hooks)
        driver_tool = None
        if permission:
            tools = active_tools(agent, block.name)
            driver_tool = next((t for t in tools if isinstance(t, DriverCapabilityTool)), None)
        call = None

        def approval_call():
            nonlocal call
            if call is None:
                if (
                    snapshot is None
                    or block.id != identifier
                    or task is not self.task
                    or task.closed
                ):
                    raise AwError("qwenpaw_original_model_call_required")
                candidate = Call(self, agent, block, *snapshot)
                if driver_tool is not None and candidate.tool is not driver_tool:
                    raise AwError("qwenpaw_approval_snapshot_changed")
                call = candidate
            return call

        # A neutral callback also delivers shadow steps. Only matching enforcing
        # asks need the exact dispatch snapshot. Service selects all other steps.
        if any(h.get("ask") and enforces_tool(h, block.name) for h in before):
            approval_call()
        # Keep the approval journal's skipped shadow records for unmatched calls.
        audit_shadow = any(h["event"] == "tool.before" and h.get("shadow") for h in hooks)
        if (before or audit_shadow) and not await self.evaluate("tool.before", agent, block, call):
            yield ToolResponse(
                id=block.id,
                state=ToolResultState.DENIED,
                content=[TextBlock(text="Tool blocked by AW policy")],
            )
            return
        # A selected Driver can allow or deny natively without opening a gate.
        # Its exact approval snapshot is needed only when it requests a decision.
        async with aclosing(next_handler(**input_kwargs)) as stream:
            while True:
                token = driver.current.set(approval_call if driver_tool is not None else None)
                try:
                    item = await anext(stream)
                except StopAsyncIteration:
                    return
                finally:
                    driver.current.reset(token)
                yield item


class QwenPawApprovalPlugin:
    """Register before native agent construction; the host supplies each tool's effective cwd."""

    def __init__(self, *, endpoint, target, on_approval_requested, tool_cwd, cwd=None):
        if version("qwenpaw") != "2.2.2.post1" or version("agentscope") != "2.0.10":
            raise AwError("qwenpaw_approval_version_unsupported")
        if not callable(tool_cwd):
            raise AwError("qwenpaw_effective_cwd_required")
        self.tool_cwd, self.remove = tool_cwd, None
        self.instance = Instance(
            endpoint=endpoint,
            target=target,
            cwd=cwd,
            availability="required",
            capabilities={**PROFILE, "events": EVENTS},
            install=self.ready,
            on_approval_requested=on_approval_requested,
        )

    @classmethod
    def from_config(
        cls, config_file, *, target=None, descriptor_file=None, executable="aw", **options
    ):
        wiring = load_configuration(
            config_file,
            PROFILE,
            target,
            executable,
            descriptor_file=descriptor_file,
            requires_service=True,
        )
        return cls(endpoint=wiring["endpoint"], target=wiring["target"], **options)

    def ready(self, routes):
        return self.remove is not None and all(h["event"] in EVENTS for h in routes["hooks"])

    def register(self, api):
        hooks = ExitStack()
        hooks.callback(driver.install())
        previous = vars(QwenPawAgent).get("reply_stream")
        original = QwenPawAgent.reply_stream

        @wraps(original)
        def reply_stream(agent, *args, **kwargs):
            native = original(agent, *args, **kwargs)
            if any(
                isinstance(m, Middleware) and m.instance is self.instance
                for m in agent._reply_middlewares
            ):
                return owned_reply_stream(native, agent)
            return native

        # The pinned class inherits Agent.reply_stream. Remove only our own
        # override on shutdown so other agents keep their native entry point.
        def restore():
            if QwenPawAgent.reply_stream is reply_stream:
                if previous is None:
                    del QwenPawAgent.reply_stream
                else:
                    QwenPawAgent.reply_stream = previous

        QwenPawAgent.reply_stream = reply_stream
        hooks.callback(restore)
        self.remove = hooks.close
        try:
            api.register_middleware(lambda ctx, config: Middleware(self), priority=1000)
            api.register_startup_hook("aw-approval-connect", self.startup)
            api.register_shutdown_hook("aw-approval-close", self.close)
        except BaseException:
            self.remove()
            self.remove = None
            raise

    async def startup(self):
        self.instance.listen(automatic=True)

    async def close(self):
        try:
            await close_plugin(self.instance)
        finally:
            if self.remove:
                self.remove()
                self.remove = None
