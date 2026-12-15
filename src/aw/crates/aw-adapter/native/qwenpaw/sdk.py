"""Application-installed QwenPaw middleware using the public SDK task transport."""

import json
import logging
from typing import Any, AsyncGenerator, Callable
from uuid import uuid4

from agentscope.middleware import MiddlewareBase
from agentscope.tool import ToolResponse
from aw_sdk import AwError, Instance, Task
from aw_sdk.admission import report_attachment_fault
from .plugin import (
    active_step, adopt_reply, enforces_tool, observe_session_start, tool_event,
    unavailable_tool, validate_hooks,
)
from .aw_skill import skill_context, metadata as skill_metadata, verify as verify_skill
from .aw_submission import submission_text, SubmissionDenied


async def close_plugin(instance):
    try:
        await instance.close()
    except Exception as error:
        logging.getLogger(__name__).warning("AW shutdown failed error=%s", type(error).__name__)


class Request:
    """Keep a reply Scope until its native tool generators have also drained."""

    def __init__(self, task: Task | None) -> None:
        self.task = task
        self.tools = 0
        self.reply_done = False

    async def release(self) -> None:
        if self.reply_done and self.tools == 0 and self.task is not None:
            await self.task.close_attachment()


class QwenPawMiddleware(MiddlewareBase):
    """One immutable Scope per native reply; native tools are never replayed."""

    def __init__(self, instance: Instance, started_sessions: set[str]) -> None:
        self.instance = instance
        self.started_sessions = started_sessions
        self.config: dict = {"hooks": []}
        self.active: Request | None = None
        self.busy = False

    async def on_reply(
        self, agent: Any, input_kwargs: dict, next_handler: Callable
    ) -> AsyncGenerator[Any, None]:
        if self.busy:
            raise AwError("sdk_agent_busy")
        self.busy = True
        try:
            request = Request(await self.instance.task())
        except Exception as error:
            # Text continues; configured input and every tool are refused below.
            report_attachment_fault(self.instance, error)
            request = Request(None)
        except BaseException:
            self.busy = False
            raise
        self.active = request
        task = request.task
        stream = None
        try:
            hooks = task.routes["hooks"] if task is not None else []
            if (task is None or task.fallback) and "input.submit" in self.instance.capabilities["events"]:
                raise SubmissionDenied("AW could not check the submission")
            if task is not None and not task.fallback:
                session_id = getattr(getattr(agent, "state", None), "session_id", None)
                await observe_session_start(
                    self.started_sessions, session_id, task.routes["hooks"], task
                )
            turn_id = str(uuid4())
            for hook in hooks:
                if hook["event"] != "input.submit":
                    continue
                text = submission_text(input_kwargs.get("inputs"))
                if text is None:
                    continue
                payload = {
                    "event": "input.submit",
                    "session_id": agent.state.session_id,
                    "aw_turn_id": turn_id,
                    "input_text": text,
                }
                try:
                    code, stdout, _ = await task.invoke_native(hook, payload)
                except Exception:
                    raise SubmissionDenied("AW could not check the submission") from None
                if task.fallback:
                    raise SubmissionDenied("AW could not check the submission")
                if code == 2:
                    raise SubmissionDenied("Input blocked by AW policy")
                if code != 0 or stdout.strip():
                    raise AwError("invalid_submission_response")
            stream = next_handler(**input_kwargs)
            async for item in stream:
                yield item
        finally:
            try:
                if stream is not None:
                    await stream.aclose()
            finally:
                self.active = None
                self.busy = False
                request.reply_done = True
                await request.release()

    async def on_acting(
        self, agent: Any, input_kwargs: dict, next_handler: Callable
    ) -> AsyncGenerator[Any, None]:
        request = self.active
        if request is None:
            raise AwError("sdk_task_required")
        task = request.task
        call = input_kwargs["tool_call"]
        if task is None or (task.fallback and not task.binding and "replace_result" in
                            self.instance.capabilities["events"].get("tool.after", [])):
            yield unavailable_tool(call.id)
            return
        # This middleware runs inside native publication. Only the resident
        # plugin can protect streams, stored snapshots and background delivery.
        if any(h.get("assurance") != "best_effort" and (h.get("replace_result") or h.get("on_error") == "withhold_result")
               for h in task.routes["hooks"] if enforces_tool(h, call.name)):
            yield unavailable_tool(call.id)
            return
        request.tools += 1
        # Keep task-local route metadata off shared middleware instances.
        active = Acting(task)
        stream = active.run(agent, input_kwargs, next_handler)
        try:
            async for item in stream:
                yield item
        finally:
            try:
                await stream.aclose()
            finally:
                request.tools -= 1
                await request.release()


class Acting:
    def __init__(self, task: Task) -> None:
        self.task = task
        self.config = {"hooks": task.routes["hooks"]}

    async def evaluate(
        self, agent: Any, call: Any, response: ToolResponse | None = None
    ) -> ToolResponse | None:
        event = "tool.before" if response is None else "tool.after"
        hooks = tool_event(self.config["hooks"], event, call.name)
        if not hooks:
            return response
        required = response is None and any(h.get("assurance") != "best_effort" and enforces_tool(h, call.name) for h in hooks)
        if self.task.fallback:
            return unavailable_tool(call.id) if required else response
        started = None
        try:
            payload = {
                "event": event,
                "session_id": agent.state.session_id,
                "tool_call": call.model_dump(mode="json"),
                **skill_metadata(),
            }
            if response is not None:
                payload["tool_response"] = response.model_dump(mode="json")
                hooks.reverse()
            updated = None
            for hook in hooks:
                # invoke_native drains transport failures. We own failures during adoption.
                started = None
                reply = await self.task.invoke_native(hook, payload)
                started = hook
                current = adopt_reply(hook, payload, reply)
                if self.task.fallback:
                    return unavailable_tool(call.id) if required else response
                if event == "tool.before":
                    if isinstance(current, ToolResponse):
                        return current
                    verify_skill()
                    if current is not None:
                        updated = current["aw_updated_input"]
                elif current is not None:
                    payload["tool_response"] = current.model_dump(mode="json")
                    response = current
            if updated is not None:
                call.input = json.dumps(updated, ensure_ascii=False, allow_nan=False)
        except BaseException as error:
            # A later step may fail to encode the result of an already open event.
            if started is not None:
                await self.task.abort_event(started, payload)
            if not isinstance(error, Exception):
                raise
            logging.getLogger(__name__).warning("AW %s failed error=%s", event, type(error).__name__)
            if required:
                return unavailable_tool(call.id)
        return response

    @skill_context
    async def run(
        self, agent: Any, input_kwargs: dict, next_handler: Callable
    ) -> AsyncGenerator[Any, None]:
        call = input_kwargs["tool_call"]
        denied = await self.evaluate(agent, call)
        if denied is not None:
            yield denied
            return
        stream = next_handler(**input_kwargs)
        try:
            async for item in stream:
                if isinstance(item, ToolResponse):
                    item = await self.evaluate(agent, call, item)
                yield item
        finally:
            await stream.aclose()


class QwenPawPlugin:
    """Install through the native PluginAPI before the App startup hook runs."""

    @staticmethod
    def from_config(config_file: str, **options: Any):
        """Select the first protection boundary from the canonical AW configuration."""
        from .configured import from_config

        return from_config(config_file, **options)

    def __init__(self, instance: Instance, *, automatic: bool = False) -> None:
        self.instance = instance
        self.automatic = automatic
        self.registered = False

    def ready(self, routes: dict) -> bool:
        validate_hooks(routes)
        if any(h.get("assurance") != "best_effort" and (h.get("replace_result") or h.get("on_error") == "withhold_result")
               for h in routes["hooks"] if active_step(h)):
            raise AwError("qwenpaw_result_protection_requires_resident")
        return self.registered

    def register(self, api: Any) -> None:
        if self.registered:
            raise AwError("sdk_hooks_already_installed")
        started_sessions = set()
        api.register_middleware(
            lambda _ctx, _config: QwenPawMiddleware(self.instance, started_sessions), priority=100
        )
        self.registered = True
        api.register_startup_hook("aw-sdk-connect", self.startup)
        api.register_shutdown_hook("aw-sdk-close", self.shutdown)

    async def startup(self) -> None:
        self.instance.listen(automatic=self.automatic)

    async def shutdown(self):
        await close_plugin(self.instance)
