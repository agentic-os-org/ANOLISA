"""Scope Chat Completions dispatch to one AgentScope inference."""

import asyncio
import hashlib
import json
from contextlib import AsyncExitStack, aclosing, contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from importlib import import_module
from inspect import isasyncgen
from time import monotonic
from uuid import uuid4


@dataclass
class _Inference:
    request_id: str
    owner: asyncio.Task
    cancellations: int
    clients: AsyncExitStack
    attempt: int = 0
    active: bool = True


_current = ContextVar("aw_inference", default=None)


class _Stop(BaseException):
    """Cross both SDK and AgentScope retry loops without entering fallback."""


async def check_model_steps(hooks, payload, verify, invoke, diagnostic, denied,
                            faults=(OSError,)):
    """Apply each step once. Scope and cancellation failures always stop dispatch."""
    verify()
    # The event budget and local transport allowance cover the entire send.
    deadline = monotonic() + (hooks[0]["budget_ms"] + 3000) / 1000
    for hook in hooks:
        failure = None
        try:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            code, stdout, stderr = await invoke(hook, payload, remaining)
        except faults as error:
            # TimeoutError and pipe failures are OSErrors. Do not log payloads.
            failure = type(error).__name__
        else:
            if stderr:
                diagnostic(stderr)
            if code == 2:
                raise denied("Model request blocked by AW policy")
            if code or stdout.strip():
                failure = f"exit {code}" if code else "unexpected stdout"
        if failure:
            diagnostic((
                f"AW model.before_request {hook['step']} failed: {failure}, "
                f"on_error={hook['on_error']}\n"
            ).encode())
        verify()
        if failure and hook["on_error"] != "report":
            raise denied("AW model check failed")


@contextmanager
def bind_model(agent, guarded, verify):
    """Install the last model middleware only for an admitted reply."""
    owner = agent
    original = agent._call_model
    middlewares = agent._model_call_middlewares

    def bound():
        verify()
        if (agent._call_model is not infer or agent._model_call_middlewares is not installed
                or not installed or installed[-1] is not gate):
            raise RuntimeError("AW model binding changed during the reply")

    class FinalModel:
        async def on_model_call(self, agent, input_kwargs, next_handler):
            try:
                if agent is not owner:
                    raise RuntimeError("AW model Agent changed during the reply")
                bound()
                model = await guarded(input_kwargs["current_model"])
            except Exception as error:
                # An unsupported route must not cause a native retry or fallback.
                raise _Stop from error
            return await next_handler(current_model=model)

    async def infer(*args, **kwargs):
        bound()
        return await _checked_inference(original, *args, **kwargs)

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


async def _checked_inference(call, *args, **kwargs):
    """Keep one identity across model routing, fallback and transport retries."""
    # A previous reply may have handled cancellation without clearing the task count.
    owner = asyncio.current_task()
    async with AsyncExitStack() as clients:
        inference = _Inference(uuid4().hex, owner, owner.cancelling(), clients)
        clients.callback(setattr, inference, "active", False)
        token = _current.set(inference)
        try:
            result = await call(*args, **kwargs)
        except _Stop as stop:
            raise stop.__cause__ from None
        finally:
            _current.reset(token)
        # QwenPaw can retry or select a fallback while consuming a stream.
        if isasyncgen(result):
            return _checked_stream(result, clients.pop_all())
        return result


async def _checked_stream(stream, clients):
    async with clients, aclosing(stream):
        try:
            async for chunk in stream:
                yield chunk
        except _Stop as stop:
            raise stop.__cause__ from None


async def checked_client(model, check):
    """Return a model copy with a dispatch check scoped to the current inference."""
    from openai import AsyncOpenAI
    from openai._base_client import AsyncHttpxClientWrapper

    inference = _current.get()
    if inference is None or not inference.active:
        raise RuntimeError("AW model call requires an active inference")
    original = model.client
    client = original._client
    if (
        type(original) is not AsyncOpenAI or type(client) is not AsyncHttpxClientWrapper
        or client.is_closed or client.auth is not None or any(client.event_hooks.values())
    ):
        raise RuntimeError("AW model check requires the default OpenAI HTTP client")
    # The pinned OpenAI SDKs use httpx and httpx2 respectively.
    backend = type(client._transport).__module__
    if backend not in ("httpx", "httpx2"):
        raise RuntimeError("AW requires the standard HTTP transport")
    http = import_module(backend)

    class Transport(http.AsyncBaseTransport):
        async def handle_async_request(self, request):
            try:
                if not inference.active:
                    raise RuntimeError("AW inference has ended")
                transport = client._transport_for_url(request.url)
                if (
                    type(transport) is not http.AsyncHTTPTransport
                    or request.method != "POST" or not request.url.path.endswith("/chat/completions")
                    or request.headers.get("content-encoding", "identity") != "identity"
                    or type(request.stream) is not http.ByteStream
                ):
                    raise RuntimeError("AW requires a buffered Chat Completions request")
                body = request.content
                if type(body) is not bytes:
                    raise RuntimeError("AW requires immutable JSON bytes")
                inference.attempt += 1
                await check({
                    "request_id": inference.request_id,
                    "attempt": inference.attempt,
                    "api": "chat-completions",
                    "model": json.loads(body)["model"],
                    "body_sha256": hashlib.sha256(body).hexdigest(),
                })
                if not inference.active or inference.owner.cancelling() > inference.cancellations:
                    raise asyncio.CancelledError
            except Exception as error:
                raise _Stop from error
            # Leave transport failures to the original client's retry policy.
            return await transport.handle_async_request(request)

    # Reuse the native connection pool without mutating or closing a shared client.
    guarded = await inference.clients.enter_async_context(http.AsyncClient(
        transport=Transport(), trust_env=False, follow_redirects=False,
        headers=client.headers, cookies=client.cookies, timeout=client.timeout,
    ))
    selected = copy(model)
    selected.client = original.with_options(http_client=guarded)
    return selected
