"""Check events within the active resident reply."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import logging
from uuid import uuid4


class SubmissionDenied(RuntimeError):
    """An explicit refusal stops the reply while keeping the Agent reusable."""


@contextmanager
def model_boundary(owner):
    """Bind only this reply's model retries to its acknowledged task."""
    hooks = [h for h in owner.config["hooks"] if h["event"] == "model.before_request"]
    if not hooks:
        yield
        return

    from contextvars import Context
    from copy import copy
    from functools import partial
    from importlib.metadata import version
    from types import SimpleNamespace
    from qwenpaw.agents.react_agent import QwenPawAgent
    from qwenpaw.providers.fallback_chat_model import FallbackChatModel
    from qwenpaw.providers.openai_chat_model_compat import OpenAIChatModelCompat
    from qwenpaw.providers.retry_chat_model import RetryChatModel
    from qwenpaw.token_usage.model_wrapper import TokenRecordingModelWrapper
    from .aw_model import checked_client, checked_inference

    agent = owner.agent
    if (
        type(agent) is not QwenPawAgent or "_call_model" in vars(agent)
        or version("qwenpaw") != "2.2.2.post1" or version("agentscope") != "2.0.10"
        or version("openai") != "2.33.0" or version("httpx") != "0.29.0"
    ):
        raise SubmissionDenied("AW requires the verified QwenPaw model stack")

    original = agent._call_model
    middlewares = agent._model_call_middlewares
    scope = owner.scope

    def verify():
        owner.check()
        if (
            owner.scope is not scope or owner.request_done or owner.session != agent.state.session_id
            or agent._call_model is not infer or agent._model_call_middlewares is not installed
            or not installed or installed[-1] is not gate
        ):
            raise SubmissionDenied("AW model binding changed during the reply")

    async def check(request):
        verify()
        payload = {"event": "model.before_request", "session_id": owner.session, "model_request": request}
        if agent.state.reply_id:
            payload["turn_id"] = agent.state.reply_id
        for hook in hooks:
            code, stdout, _ = await scope.invoke_native(hook, payload)
            if code == 2:
                raise SubmissionDenied("Model request blocked by AW policy")
            if code or stdout.strip():
                raise SubmissionDenied("AW model check failed")
            verify()

    async def guarded(model):
        # Preserve the App factory's retry, usage and fallback behavior. Only
        # private copies may reference a client bound to this inference.
        if type(model) is OpenAIChatModelCompat:
            return await checked_client(model, check)
        if type(model) is RetryChatModel and type(model._inner) is TokenRecordingModelWrapper:
            route = copy(model)
            route._inner = copy(model._inner)
            route._inner._model = await guarded(model._inner._model)
            return route
        if type(model) is FallbackChatModel:
            chain = copy(model)
            chain._models = [await guarded(route) for route in model._models]
            # Early stream cleanup can run in another task. Keep the native
            # route token and its reset in the same per-inference context.
            context = Context()
            active = model._active_model_var
            context.run(active.set, chain._models[0])
            chain._active_model_var = SimpleNamespace(
                get=partial(context.run, active.get),
                set=partial(context.run, active.set),
                reset=partial(context.run, active.reset),
            )
            return chain
        raise SubmissionDenied("AW requires QwenPaw OpenAI Chat Completions")

    class FinalModel:
        async def on_model_call(self, agent, input_kwargs, next_handler):
            if agent is not owner.agent:
                raise SubmissionDenied("AW model Agent changed during the reply")
            return await next_handler(current_model=await guarded(input_kwargs["current_model"]))

    async def infer(*args, **kwargs):
        verify()
        return await checked_inference(original, *args, **kwargs)

    gate = FinalModel()
    installed = [*middlewares, gate]
    agent._model_call_middlewares = installed
    agent._call_model = infer
    try:
        yield
    finally:
        if agent._call_model is infer:
            del agent._call_model
        if agent._model_call_middlewares is installed:
            agent._model_call_middlewares = middlewares


def submission_text(inputs):
    """Exclude native resumes and tool returns; retain every fresh user text block."""
    from agentscope.event import (
        ExternalExecutionResultEvent, UserConfirmResultEvent, UserInterruptEvent,
    )
    from agentscope.message import Msg, TextBlock

    if inputs is None or isinstance(inputs, (
        UserConfirmResultEvent, UserInterruptEvent, ExternalExecutionResultEvent,
    )):
        return None
    messages = inputs if isinstance(inputs, list) else [inputs]
    if any(not isinstance(message, Msg) for message in messages):
        raise ValueError("unsupported_submission_input")
    texts = []
    for message in messages:
        if message.role != "user":
            continue
        for block in message.content:
            if not isinstance(block, TextBlock):
                raise ValueError("submission_requires_text_content")
            texts.append(block.text)
    return "\n".join(texts) if texts else None


async def check_submission(owner, input_kwargs):
    """Wait for the immutable task's steps before creating the native reply stream."""
    hooks = [hook for hook in owner.config["hooks"] if hook["event"] == "input.submit"]
    if not hooks:
        return
    payload = None
    mapping_error = None
    try:
        if "inputs" not in input_kwargs:
            raise ValueError("submission_input_missing")
        text = submission_text(input_kwargs["inputs"])
        if text is None:
            return
        payload = {"event": "input.submit", "session_id": owner.session,
                   "aw_turn_id": str(uuid4()), "input_text": text}
    except (TypeError, ValueError) as error:
        mapping_error = error
    for hook in hooks:
        try:
            if mapping_error is not None:
                raise mapping_error
            middleware = owner.evaluate(owner.config, hook)
            middleware.scope = owner.scope
            code, stdout, _stderr = await middleware._invoke(payload)
            if code == 2:
                raise SubmissionDenied("Input blocked by AW policy")
            if code != 0 or stdout.strip():
                raise ValueError("invalid_submission_response")
            owner.check()
        except asyncio.CancelledError:
            raise
        except SubmissionDenied:
            raise
        except Exception as error:
            logging.getLogger(__name__).error(
                "AW input.submit step %s failed: %s; on_error=%s",
                hook["step"], type(error).__name__, hook["on_error"],
            )
            if hook["on_error"] == "block":
                raise SubmissionDenied("AW input check failed; submission blocked") from None


@contextmanager
def _during_compression(target, name, callback):
    """Restore the instance only if this attempt still owns its override."""
    original = vars(target).get(name)
    setattr(target, name, callback)
    try:
        yield
    finally:
        if getattr(target, name, None) is callback:
            if original is None:
                delattr(target, name)
            else:
                setattr(target, name, original)


async def observe_compaction(owner, agent, input_kwargs, next_handler):
    hooks = [h for h in owner.config["hooks"] if h["event"] == "compact.before"]
    if not hooks or owner.agent is not agent or owner.request_done:
        return await next_handler(**input_kwargs)

    observed = False

    async def observe(trigger):
        nonlocal observed
        if observed:
            return
        observed = True
        report = {"event": "compact.before", "session_id": owner.session,
                  "compaction": {"id": uuid4().hex, "trigger": trigger}}
        reply = getattr(agent.state, "reply_id", None)
        if reply:
            report["turn_id"] = reply
        await _observe_lifecycle(owner, hooks, report)

    manager = getattr(agent, "_context_manager", None)
    if manager is None:
        split = getattr(agent, "_split_context_for_compression", None)
        if split is None:
            return await next_handler(**input_kwargs)

        async def checked_split(*args, **kwargs):
            result = await split(*args, **kwargs)
            if result[0]:
                await observe("unknown")
            return result

        with _during_compression(agent, "_split_context_for_compression", checked_split):
            return await next_handler(**input_kwargs)

    from qwenpaw.agents.context.scroll.manager import ScrollContextManager

    if type(manager) is not ScrollContextManager:
        return await next_handler(**input_kwargs)

    # Scroll only enters the completed-turn pre-fold for automatic pressure.
    # Its synchronous candidate selector is read-only, so check it before
    # awaiting observers and leave the actual fold to the native method.
    automatic = False
    fold = manager._batch_fold_completed_tool_results
    summarize = manager._update_continuation_summary

    async def checked_fold(current, **kwargs):
        nonlocal automatic
        automatic = True
        if manager._tool_result_fold_candidates(current):
            await observe("automatic")
        return await fold(current, **kwargs)

    async def checked_summary(current, middle, **kwargs):
        if automatic and middle:
            await observe("automatic")
        return await summarize(current, middle, **kwargs)

    with (
        _during_compression(manager, "_batch_fold_completed_tool_results", checked_fold),
        _during_compression(manager, "_update_continuation_summary", checked_summary),
    ):
        return await next_handler(**input_kwargs)


async def observe_turn_stop(owner, value):
    hooks = [hook for hook in owner.config["hooks"] if hook["event"] == "turn.stop"]
    if not hooks:
        return
    from agentscope.event import ReplyEndEvent

    if not isinstance(value, ReplyEndEvent) or value.session_id != owner.session:
        return
    payload = {"event": "turn.stop", "session_id": value.session_id,
               "turn_id": value.reply_id, "reason": str(value.finished_reason)}
    await _observe_lifecycle(owner, hooks, payload)


async def _observe_lifecycle(owner, hooks, payload):
    for hook in hooks:
        try:
            middleware = owner.evaluate(owner.config, hook)
            middleware.scope = owner.scope
            code, stdout, _stderr = await middleware._invoke(payload)
            if code != 0 or stdout.strip():
                raise ValueError("invalid_lifecycle_response")
        except Exception as error:
            if payload["event"] == "turn.stop" and not isinstance(error, (OSError, ValueError, RuntimeError)):
                raise
            logging.getLogger(__name__).error(
                "AW %s step %s failed: %s", payload["event"], hook["step"], type(error).__name__
            )
