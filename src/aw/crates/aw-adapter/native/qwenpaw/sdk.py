"""Application-installed QwenPaw middleware using the public SDK task transport."""

import json
import logging
from typing import Any, AsyncGenerator, Callable
from uuid import uuid4

from agentscope.middleware import MiddlewareBase
from agentscope.tool import ToolResponse
from aw_sdk import AwError, Instance, Task
from .plugin import AwToolMiddleware, observe_session_start, selects_tool, unavailable_tool, validate_hooks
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


class Evaluation(AwToolMiddleware):
    """Retain canonical response adoption while propagating SDK execution errors."""

    async def _invoke(self, payload: dict[str, Any]) -> tuple[int, bytes, bytes]:
        return await self.scope.invoke_native(self.hook, payload)

    async def _run(self, payload: dict[str, Any]) -> ToolResponse | dict | None:
        native = {**payload, **skill_metadata()}
        try:
            result = await self._evaluate(native)
            if (
                not self.scope.fallback
                and self.hook["event"] == "tool.before"
                and (result is None or isinstance(result, dict))
            ):
                verify_skill()
            return result
        except BaseException:
            await self.scope.abort_event(self.hook, native)
            raise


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
            logging.getLogger(__name__).warning("AW admission failed error=%s", type(error).__name__)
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
        if task is None or (task.fallback and "replace_result" in
                            self.instance.capabilities["events"].get("tool.after", [])):
            yield unavailable_tool(call.id)
            return
        # This middleware runs inside native publication. Only the resident
        # plugin can protect streams, stored snapshots and background delivery.
        if any(h.get("replace_result") or h.get("on_error") == "withhold_result"
               for h in task.routes["hooks"] if selects_tool(h, call.name)):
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

    async def evaluate(self, event: str, payload: dict) -> ToolResponse | dict | None:
        result = None
        payload = dict(payload)
        hooks = [hook for hook in self.config["hooks"] if hook["event"] == event]
        if event == "tool.after":
            hooks.reverse()
        for hook in hooks:
            if self.task.fallback:
                break
            middleware = Evaluation(self.config, hook)
            middleware.scope = self.task
            try:
                current = await middleware._run(payload)
            except Exception as error:
                logging.getLogger(__name__).warning("AW callback failed error=%s", type(error).__name__)
                if event == "tool.before" and selects_tool(hook, payload["tool_call"]["name"]):
                    return unavailable_tool(payload["tool_call"]["id"])
                continue
            if current is not None:
                result = current
                if event == "tool.before" and isinstance(current, ToolResponse):
                    return current
                if event == "tool.after":
                    payload["tool_response"] = current.model_dump(mode="json")
        return None if self.task.fallback else result

    @skill_context
    async def run(
        self, agent: Any, input_kwargs: dict, next_handler: Callable
    ) -> AsyncGenerator[Any, None]:
        call = input_kwargs["tool_call"]
        payload = {
            "event": "tool.before",
            "session_id": agent.state.session_id,
            "tool_call": call.model_dump(mode="json"),
        }
        before = await self.evaluate("tool.before", payload)
        if self.task.fallback and any(
            h["event"] == "tool.before" and h["step"] != "$aw.observe" and selects_tool(h, call.name)
            for h in self.config["hooks"]
        ):
            yield unavailable_tool(call.id)
            return
        if isinstance(before, ToolResponse):
            yield before
            return
        if isinstance(before, dict):
            call.input = json.dumps(before["aw_updated_input"], ensure_ascii=False, allow_nan=False)
        stream = next_handler(**input_kwargs)
        try:
            async for item in stream:
                if isinstance(item, ToolResponse):
                    after = await self.evaluate(
                        "tool.after",
                        {
                            **payload,
                            "event": "tool.after",
                            "tool_call": call.model_dump(mode="json"),
                            "tool_response": item.model_dump(mode="json"),
                        },
                    )
                    if after is not None:
                        item = after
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
        if any(h.get("replace_result") or h.get("on_error") == "withhold_result" for h in routes["hooks"]):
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
