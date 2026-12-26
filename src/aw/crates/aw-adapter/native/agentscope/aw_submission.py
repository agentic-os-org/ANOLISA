"""Native reply admission and bounded turn ownership for the AW factory."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from concurrent.futures import Future
from contextlib import aclosing, asynccontextmanager
from contextvars import ContextVar
from typing import Any, AsyncGenerator, Callable
from threading import Lock
from uuid import uuid4

from agentscope.agent import Agent
from agentscope.event import (
    ExternalExecutionResultEvent, UserConfirmResultEvent, UserInterruptEvent,
)
from agentscope.message import Msg, TextBlock
from agentscope.middleware import MiddlewareBase

from aw_scope_ledger import (
    COMPACTION_CONTEXT_BYTES, AwTaskScope, CallbackFailure, close_turn_scope, open_turn_scope,
    cleanup_blocks_native_reply, turn_scope, wait_owned,
)


class SubmissionDenied(RuntimeError):
    """The submission did not enter native reasoning or memory."""


class ModelRequestDenied(RuntimeError):
    """AW stopped a model request before transport dispatch."""


_turn: ContextVar[dict | None] = ContextVar("aw_agentscope_turn", default=None)


# Multiple factory objects can restore the same native session in a worker.
_started_sessions: dict[tuple[int, str, str], Future | None] = {}
_sessions_lock = Lock()


async def _observe(scope, hooks: list, payload: dict) -> None:
    from aw_agentscope import AwToolMiddleware

    clock = asyncio.get_running_loop().time
    deadline = clock() + (hooks[0]["budget_ms"] + 3000) / 1000
    for hook in hooks:
        remaining = deadline - clock()
        if remaining <= 0:
            AwToolMiddleware(scope.config, hook)._log_failure("TimeoutError")
            return
        try:
            code, stdout, stderr = await scope.invoke(hook, payload, remaining)
            AwToolMiddleware._diagnostic(stderr)
            if code != 0 or stdout.strip():
                raise CallbackFailure("invalid_lifecycle_response")
        except (OSError, TimeoutError, CallbackFailure) as error:
            AwToolMiddleware(scope.config, hook)._log_failure(type(error).__name__)


def _selected_context(messages: list[Msg]) -> dict | None:
    """Keep the selected prefix intact or fall back to the attempt alone."""
    from aw_agentscope import _encode_payload

    if not 1 <= len(messages) <= 4096:
        return None
    selected = []
    remaining = COMPACTION_CONTEXT_BYTES - len(b'{"scope":"selected","messages":[]}')
    try:
        for message in messages:
            row = message.model_dump(warnings="error")
            if not isinstance(row, dict):
                return None
            # Transport checks integer ranges and Unicode separately from the
            # protocol's compact UTF-8 budget, which includes all delimiters.
            _encode_payload(row)
            encoded = json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            remaining -= len(encoded.encode("utf-8")) + (1 if selected else 0)
            if remaining < 0 or json.loads(encoded) != row:
                return None
            selected.append(row)
    except Exception:
        # A custom message serializer must not interfere with native compaction.
        return None
    return {"scope": "selected", "messages": selected}


def submission_text(inputs: Any) -> str | None:
    """Only explicit user text is new input; context and resume events stay native."""
    if inputs is None or isinstance(inputs, (
        UserConfirmResultEvent, UserInterruptEvent, ExternalExecutionResultEvent,
    )):
        return None
    messages = inputs if isinstance(inputs, list) else [inputs]
    if any(not isinstance(message, Msg) for message in messages):
        raise ValueError("AW input.submit requires native Msg or list[Msg]")
    texts = []
    for message in messages:
        if message.role != "user":
            continue
        for block in message.content:
            if not isinstance(block, TextBlock):
                raise ValueError("AW input.submit requires user text blocks")
            texts.append(block.text)
    return "\n".join(texts) if texts else None


class AwSubmissionMiddleware(MiddlewareBase):
    """Check the effective reply inputs after the application's middleware."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config

    async def on_reply(
        self, agent: Agent, input_kwargs: dict[str, Any],
        next_handler: Callable[..., AsyncGenerator[Any, None]],
    ) -> AsyncGenerator[Any, None]:
        from aw_agentscope import AwToolMiddleware, _encode_payload

        owner = _turn.get()
        if owner is None or owner["agent"] is not agent:
            raise CallbackFailure("aw_reply_requires_factory_entrypoint")
        config = owner["scope"].config
        starts = [hook for hook in config["hooks"] if hook["event"] == "session.start"]
        if starts:
            key = (os.getpid(), config["binding"], owner["session"])
            with _sessions_lock:
                first = key not in _started_sessions
                if first:
                    _started_sessions[key] = Future()
                pending = _started_sessions[key]
            if first:
                try:
                    await _observe(owner["scope"], starts, {
                        "event": "session.start", "seam": "on_reply", "session_id": owner["session"],
                    })
                finally:
                    pending.set_result(None)
                    with _sessions_lock:
                        _started_sessions[key] = None
            elif pending is not None:
                # Another factory may resume the session on a different event loop.
                await asyncio.shield(asyncio.wrap_future(pending))
        hooks = [hook for hook in config["hooks"] if hook["event"] == "input.submit"]
        # Unsupported native shapes are rejected even for report-only scans.
        text = submission_text(input_kwargs["inputs"]) if hooks else None
        if text is not None:
            payload = {"event": "input.submit", "session_id": owner["session"],
                       "aw_turn_id": owner["id"], "input_text": text}
            deadline = None
            for hook in hooks:
                if deadline is None:
                    deadline = asyncio.get_running_loop().time() + (hook["budget_ms"] + 3000) / 1000
                try:
                    _encode_payload(payload)
                    code, stdout, stderr = await owner["scope"].invoke(
                        hook, payload, max(0, deadline - asyncio.get_running_loop().time())
                    )
                    AwToolMiddleware._diagnostic(stderr)
                    if code == 2:
                        raise SubmissionDenied("Input blocked by AW policy")
                    if code != 0 or stdout.strip():
                        raise CallbackFailure("invalid_submission_response")
                except (OSError, TimeoutError, CallbackFailure) as error:
                    AwToolMiddleware(config, hook)._log_failure(type(error).__name__)
                    if hook["on_error"] == "block":
                        raise SubmissionDenied("AW input check failed; submission blocked") from error
        stops = [hook for hook in config["hooks"] if hook["event"] == "turn.stop"]
        if stops:
            from agentscope.event import ReplyEndEvent

        async with aclosing(next_handler()) as stream:
            async for item in stream:
                if stops and isinstance(item, ReplyEndEvent) and item.session_id == owner["session"]:
                    payload = {"event": "turn.stop", "session_id": item.session_id,
                               "turn_id": item.reply_id, "reason": str(item.finished_reason)}
                    await _observe(owner["scope"], stops, payload)
                yield item


async def _owned_stream(stream: AsyncGenerator, scope: Any) -> AsyncGenerator:
    """Drive native iteration and cancellation in one context with one-item demand."""
    requested = asyncio.Event()
    output = asyncio.Queue(maxsize=1)
    stopping = advancing = cancelled = False

    async def drive() -> None:
        nonlocal advancing, cancelled
        try:
            while True:
                if not stopping:
                    await requested.wait()
                    requested.clear()
                if stopping and not cancelled:
                    # Resume the suspended chain with task cancellation. The SDK
                    # consumes interruption events while unwinding tool finally
                    # blocks; GeneratorExit alone does not close its nested streams.
                    asyncio.current_task().cancel()
                    cancelled = True
                advancing = True
                try:
                    item = await anext(stream)
                finally:
                    advancing = False
                if not stopping:
                    output.put_nowait((item, None))
        except BaseException as error:
            if not stopping:
                output.put_nowait((None, error))
            elif not isinstance(error, (StopAsyncIteration, asyncio.CancelledError)):
                raise
        finally:
            await stream.aclose()

    driver = asyncio.create_task(drive())
    try:
        while True:
            requested.set()
            item, error = await output.get()
            if isinstance(error, StopAsyncIteration):
                return
            if error is not None:
                raise error
            yield item
    finally:
        stopping = True
        if advancing:
            driver.cancel()
            cancelled = True
        requested.set()

        async def settle() -> None:
            _, pending = await asyncio.wait({driver}, timeout=6)
            if pending:
                # Keep the scope fenced if native cancellation fails to settle.
                scope.tasks.add(driver)
                driver.add_done_callback(
                    lambda task: None if task.cancelled() else task.exception()
                )
                raise CallbackFailure("aw_stream_cleanup_failed")
            if not driver.cancelled():
                driver.result()

        cleanup = asyncio.create_task(settle())
        interrupted = await wait_owned(cleanup)
        cleanup.result()
        if interrupted is not None:
            raise interrupted


async def _settle_scope(scope) -> None:
    cleanup = asyncio.create_task(close_turn_scope(scope))
    interrupted = await wait_owned(cleanup)
    cleanup.result()
    if interrupted is not None:
        raise interrupted


class AwSubmissionAgent(Agent):
    """Keep public reply lifetime around the SDK's nested async generators."""

    def __init__(self, *args: Any, aw_config: dict[str, Any], aw_execution_factory=None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._aw_config = aw_config
        self._aw_execution_factory = aw_execution_factory
        self._aw_busy = False
        self._aw_pid = os.getpid()

    async def _split_context_for_compression(self, *args: Any, **kwargs: Any) -> Any:
        split = await super()._split_context_for_compression(*args, **kwargs)
        # AgentScope checks the threshold on every reasoning step. An empty
        # split is retried with a smaller reserve before the summary is built.
        owner = _turn.get()
        if owner is not None and owner["agent"] is not self:
            owner = None
        config = owner["scope"].config if owner else self._aw_config
        if any(h["event"] == "compact.before" for h in config["hooks"]) and split[0]:
            try:
                await self._observe_compaction(owner, split[0])
            except Exception as error:
                logging.getLogger(__name__).warning("AW compact.before failed: %s", type(error).__name__)
        return split

    async def _observe_compaction(self, owner: dict | None, messages: list[Msg]) -> None:
        report = {"event": "compact.before", "session_id": self.state.session_id,
                  "compaction": {"id": uuid4().hex, "trigger": "unknown"}}
        from aw_private import current_execution

        if owner is not None:
            if self.state.reply_id:
                report["turn_id"] = self.state.reply_id
            scope = owner["scope"]
        else:
            # A direct compress_context() call has no reply or turn identity.
            scope = await open_turn_scope(self._aw_config, self._aw_execution_factory)
            token = current_execution.set(scope.execution.lease if scope.execution else None)
        try:
            hooks = [h for h in scope.config["hooks"] if h["event"] == "compact.before"]
            if any(h.get("include_compaction_context") is True for h in hooks):
                context = _selected_context(messages)
                if context is not None:
                    report["compaction_context"] = context
            if hooks:
                await _observe(scope, hooks, report)
        finally:
            if owner is None:
                try:
                    await _settle_scope(scope)
                finally:
                    current_execution.reset(token)

    @asynccontextmanager
    async def _aw_reply(self) -> AsyncGenerator[None, None]:
        if self._aw_pid != os.getpid():
            raise CallbackFailure("aw_reply_worker_changed")
        parent = _turn.get()
        checked_parent = parent is not None and any(
            hook["event"] == "input.submit" for hook in parent["scope"].config["hooks"]
        )
        if self._aw_busy or checked_parent:
            raise CallbackFailure("aw_concurrent_or_nested_reply_unsupported")
        session = self.state.session_id
        if not isinstance(session, str) or not session.strip() or len(session.encode()) > 512:
            raise ValueError("AW reply requires a bounded session_id")
        self._aw_busy = True
        scope = None
        from aw_private import current_execution

        token = scope_token = execution_token = None
        try:
            try:
                scope = await open_turn_scope(self._aw_config, self._aw_execution_factory)
            except (CallbackFailure, OSError, TimeoutError, ValueError):
                if (self._aw_execution_factory is not None
                        or self._aw_config.get("native_fallback") is not True
                        or cleanup_blocks_native_reply()):
                    raise
                from aw_agentscope import AwToolMiddleware

                AwToolMiddleware._diagnostic(b"AW optional reply scope unavailable\n")
                # An unconfirmed child stays owned by the ledger. Keep this
                # native reply separate from it and never replay the handler.
                scope = AwTaskScope({**self._aw_config, "hooks": []})
                scope.failed = True
            execution_token = current_execution.set(scope.execution.lease if scope.execution else None)
            scope_token = turn_scope.set(scope)
            token = _turn.set({"agent": self, "scope": scope, "session": session, "id": uuid4().hex})
            hooks = [h for h in scope.config["hooks"] if h["event"] == "model.before_request"]
            if hooks:
                with self._aw_model_boundary(scope, hooks, session):
                    yield
            else:
                yield
        finally:
            try:
                if scope is not None:
                    await _settle_scope(scope)
                    if not scope.closed or scope.reservation is not None:
                        error = sys.exc_info()[1]
                        optional = (self._aw_execution_factory is None
                                    and self._aw_config.get("native_fallback") is True
                                    and not any(not task.done() for task in scope.tasks))
                        if not optional and (error is None or isinstance(error, GeneratorExit)):
                            raise CallbackFailure("aw_scope_cleanup_failed")
                        from aw_agentscope import AwToolMiddleware

                        AwToolMiddleware._diagnostic(b"AW reply scope cleanup failed\n")
            finally:
                if execution_token is not None:
                    current_execution.reset(execution_token)
                if token is not None:
                    _turn.reset(token)
                if scope_token is not None:
                    turn_scope.reset(scope_token)
                self._aw_busy = False

    async def reply(self, inputs: Any = None, structured_schema: Any = None) -> Msg:
        async with self._aw_reply():
            return await super().reply(inputs, structured_schema)

    async def reply_stream(
        self, inputs: Any = None, structured_schema: Any = None, yield_final_msg: bool = False,
    ) -> AsyncGenerator[Any, None]:
        async with self._aw_reply():
            async with aclosing(_owned_stream(super().reply_stream(
                inputs, structured_schema, yield_final_msg
            ), turn_scope.get())) as stream:
                async for item in stream:
                    yield item

    def _aw_validate_models(self) -> None:
        from importlib.metadata import version
        from agentscope.model import OpenAIChatModel

        if (
            version("agentscope") != "2.0.6"
            or version("openai") != "3.46.0"
            or version("httpx2") != "2.17.0"
            or "_call_model" in vars(self) or type(self)._call_model is not Agent._call_model
            or type(self.model) is not OpenAIChatModel
            or (self.model_config.fallback_model is not None
                and type(self.model_config.fallback_model) is not OpenAIChatModel)
        ):
            raise CallbackFailure("aw_unsupported_chat_model")

    def _aw_model_boundary(self, scope: AwTaskScope, hooks: list, session: str) -> Any:
        from agentscope.model import OpenAIChatModel
        from aw_agentscope import AwToolMiddleware
        from aw_model import bind_model, check_model_steps, checked_client

        self._aw_validate_models()

        def verify() -> None:
            if (turn_scope.get() is not scope or self.state.session_id != session
                    or scope.closed or scope.failed):
                raise CallbackFailure("aw_model_scope_changed")

        async def check(request: dict) -> None:
            payload = {"event": "model.before_request", "session_id": session,
                       "model_request": request}
            if self.state.reply_id:
                payload["turn_id"] = self.state.reply_id
            await check_model_steps(
                hooks, payload, verify, scope.invoke, AwToolMiddleware._diagnostic, ModelRequestDenied,
            )

        async def guarded(model: Any) -> Any:
            if type(model) is not OpenAIChatModel:
                raise CallbackFailure("aw_unsupported_chat_model")
            return await checked_client(model, check)

        return bind_model(self, guarded, verify)
