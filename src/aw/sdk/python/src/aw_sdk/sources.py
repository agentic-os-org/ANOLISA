"""Framework-free language-level Hook Source runtime over aw-hook-source/v1."""

from __future__ import annotations

import asyncio
import functools
import inspect
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Iterable, Mapping
from uuid import uuid4

from aw_sdk._execution_context import ExecutionContext, current_execution_context
from aw_sdk._source_helpers import (
    ActiveStream,
    compaction_fields,
    Instrumentation,
    default_extract_text,
    instrumentation_specs,
    isolate_call_args,
    model_request_fields,
    normalize_json,
    patch_method,
    snapshot_tool_input,
    tool_executed,
    validate_identity,
)
from aw_sdk._source_mutation import build_tool_wrapper
from aw_sdk._source_profile import (
    DEFAULT_EVENTS,
    DEFAULT_MAX_STREAM_BYTES,
    SOURCE_PROTOCOL,
    SourceDenied,
    SourceResultWithheld,
    ToolRoutes,
    confirm_source_routes,
    emit_tool_gate,
    session_events,
    skipped_tool_decision,
    source_capabilities,
    source_presenter,
    tool_sources,
)
from aw_sdk.admission import Admission
from aw_sdk.client import _UNSET, Instance, Task
from aw_sdk.transport import AwError

DEFAULT_MAX_STREAM_ITEMS = 1024
_INSTRUMENTED_ATTR = "_aw_source_wrapped"

__all__ = [
    "DEFAULT_EVENTS",
    "DEFAULT_MAX_STREAM_BYTES",
    "DEFAULT_MAX_STREAM_ITEMS",
    "ExecutionContext",
    "Instrumentation",
    "LanguageSource",
    "SOURCE_PROTOCOL",
    "SourceDenied",
    "SourceResultWithheld",
    "SourceSession",
    "confirm_source_routes",
    "current_execution_context",
    "source_capabilities",
]


@dataclass
class _NativeStep:
    # Clearing the owner also revokes contexts copied during native execution.
    owner: object | None


class SourceSession:
    """Per-request semantic session backed by one immutable Admission and Task."""

    def __init__(
        self,
        source: "LanguageSource",
        *,
        session_id: str | None = None,
        events: Iterable[str] | None = None,
        timeout_ms: int = 5000,
        cwd: str | None = None,
        environment: dict[str, str] | None = None,
    ) -> None:
        self._source = source
        self.session_id = validate_identity(str(uuid4()) if session_id is None else session_id)
        self.events = session_events(source.instance.capabilities, events)
        self.admission = Admission(
            source.instance,
            events=list(self.events),
            timeout_ms=timeout_ms,
            cwd=cwd,
            environment=environment,
        )
        self._tools: ToolRoutes | None = None
        self.closed = False
        self._instrumentations: list[Instrumentation] = []
        self._active_streams: set[ActiveStream] = set()
        self._active_calls: set[asyncio.Future[None]] = set()
        self._native_step: ContextVar[_NativeStep | None] = ContextVar(
            "aw_native_step", default=None
        )
        self._task_closed = False
        self._closing: asyncio.Task[BaseException | None] | None = None
        if source._closed:
            raise AwError("source_closed")
        source._sessions.add(self)

    @property
    def task(self) -> Task | None:
        return self.admission.task

    @property
    def fallback(self) -> bool:
        return self.admission.fallback

    @property
    def tool_owners(self) -> Mapping[str, str] | None:
        """Return the fixed tool assignments after a dual-source session prepares."""
        return getattr(self.task, "tool_owners", None)

    def _observe_after(self, name: str | None = None) -> bool:
        return not self.fallback and self._tools is not None and self._tools.after(name)

    def _strict_after(self, name: str | None = None) -> bool:
        return not self.fallback and self._tools is not None and self._tools.strict(name)

    def _native_owner(self) -> object | None:
        permit = self._native_step.get()
        return permit.owner if permit is not None else None

    @contextmanager
    def _admitted_native_step(self, owner: object) -> Iterator[None]:
        permit = _NativeStep(owner)
        token = self._native_step.set(permit)
        try:
            yield
        finally:
            permit.owner = None
            self._native_step.reset(token)

    def _require_open(self) -> None:
        if self.closed and (self._task_closed or self._native_owner() is None):
            raise AwError("source_session_closed")

    def _begin_call(self) -> asyncio.Future[None]:
        """Hold the Task until the admitted operation settles on this loop."""
        self._require_open()
        settled = asyncio.get_running_loop().create_future()
        self._active_calls.add(settled)
        settled.add_done_callback(self._active_calls.discard)
        return settled

    async def _run_admitted_call(self, fn: Callable[[], Any]) -> Any:
        settled = self._begin_call()
        try:
            result = fn()
            return await result if inspect.isawaitable(result) else result
        finally:
            settled.set_result(None)

    async def prepare(self) -> None:
        self._require_open()
        await self.admission.prepare()
        if self.task is not None and not self.fallback:
            if not self.task._active_scope():
                raise getattr(self.task, "connection_error", None) or AwError("task_closed")
            hooks = self.task.routes["hooks"]
            if not self._tools or hooks is not self._tools.hooks or len(hooks) != self._tools.count:
                self._tools = ToolRoutes(self._source.instance.capabilities, hooks, self.events)
        self._require_open()

    def _session_identity(self, session_id: str | None) -> str:
        return self.session_id if session_id is None else validate_identity(session_id)

    async def _lifecycle(
        self, event: str, *, session_id: str | None = None, session_epoch: str | None = None, **fields: Any
    ) -> dict[str, str]:
        resolved_session = self._session_identity(session_id)
        if session_epoch is not None:
            fields["session_epoch"] = validate_identity(session_epoch)
        if event not in self.events:
            raise AwError("semantic_event_unavailable")
        await self.prepare()

        async def emit() -> dict[str, str]:
            decision = await self._emit_admitted_lifecycle(
                event, resolved_session, **fields
            )
            if decision["decision"] == "block":
                return decision
            self._require_open()
            return decision

        return await self._run_admitted_call(emit)

    async def _emit_admitted_lifecycle(
        self, event: str, session_id: str, **fields: Any
    ) -> dict[str, str]:
        assert self.task is not None
        return await self.task.emit(event, {"session_id": session_id, **fields})

    async def compact_before(
        self, trigger: str, *, operation_id: str | None = None,
        context_revision: str | None = None, session_id: str | None = None,
        turn_id: str | None = None, context: dict[str, Any] | None = None,
    ) -> None:
        """Notify observers once the application has selected a compaction attempt."""
        fields = compaction_fields(trigger, operation_id, context_revision, turn_id)
        if context is not None:
            fields["compaction_context"] = context
        await self._lifecycle("compact.before", session_id=session_id, **fields)

    async def session_start(
        self, *, session_id: str | None = None, session_epoch: str | None = None
    ) -> dict[str, str]:
        """Observe native session admission before processing its first turn."""
        return await self._lifecycle("session.start", session_id=session_id, session_epoch=session_epoch)

    async def before_model_request(
        self, *, request_id: str, attempt: int, model: str, api: str, body: bytes,
        turn_id: str | None = None, session_id: str | None = None,
    ) -> dict[str, str]:
        """Check one attempt. The caller sends the same bytes only on approval."""
        fields = model_request_fields(request_id, attempt, model, api, body, turn_id)
        return await self._lifecycle("model.before_request", session_id=session_id, **fields)

    async def turn_stop(
        self, turn_id: str, reason: str, *, attempt_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, str]:
        """Check a stop attempt; the caller adopts block at the native boundary."""
        fields = {"turn_id": validate_identity(turn_id), "reason": validate_identity(reason)}
        if attempt_id is not None:
            fields["attempt_id"] = validate_identity(attempt_id)
        return await self._lifecycle("turn.stop", session_id=session_id, **fields)

    async def session_end(
        self, reason: str, *, session_id: str | None = None, session_epoch: str | None = None
    ) -> dict[str, str]:
        """Observe actual native session termination before releasing the Scope."""
        return await self._lifecycle(
            "session.end", session_id=session_id, session_epoch=session_epoch, reason=validate_identity(reason)
        )

    async def submit(
        self, text: str, *, turn_id: str | None = None, session_id: str | None = None
    ) -> dict[str, str]:
        """Emit input.submit and raise SourceDenied when AW blocks."""
        self._require_open()
        if "input.submit" not in self.events:
            raise AwError("semantic_event_unavailable")
        if not isinstance(text, str):
            raise AwError("source_input_text_required")
        resolved_session = self._session_identity(session_id)
        resolved_turn = validate_identity(str(uuid4()) if turn_id is None else turn_id)
        decision = await self._lifecycle(
            "input.submit", session_id=resolved_session, turn_id=resolved_turn, text=text
        )
        if decision["decision"] == "block":
            raise SourceDenied("input.submit", session_id=resolved_session, turn_id=resolved_turn)
        return decision

    async def before_tool(
        self,
        name: str,
        tool_input: Mapping[str, Any],
        *,
        call_id: str | None = None,
        session_id: str | None = None,
        raw_input_json: str | None = None,
        verify_native: Callable | None = None,
        tool_source: str | None = None,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        return await emit_tool_gate(
            self, "tool.before", name, tool_input,
            call_id=call_id, session_id=session_id, tool_source=tool_source,
            raw_input_json=raw_input_json, verify_native=verify_native,
        )

    async def permission_request(
        self,
        name: str,
        tool_input: Mapping[str, Any],
        *,
        call_id: str | None = None,
        session_id: str | None = None,
        raw_input_json: str | None = None,
        verify_native: Callable | None = None,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        return await emit_tool_gate(
            self,
            "permission.request",
            name,
            tool_input,
            call_id=call_id,
            session_id=session_id,
            raw_input_json=raw_input_json, verify_native=verify_native,
        )

    async def after_tool(
        self, name: str, tool_input: Mapping[str, Any], result: Any, *, call_id: str,
        session_id: str | None = None,
        tool_source: str | None = None,
    ) -> dict[str, Any]:
        """Emit tool.after with original snapshot and normalized result; enforce withholding."""
        with tool_executed():
            self._require_open()
            resolved_session = self._session_identity(session_id)
            if "tool.after" not in self.events:
                return {"decision": "continue", "coverage": "not_configured"}
            await self.prepare()
            return await self._run_admitted_call(
                lambda: self._after_admitted_tool(
                    name, tool_input, result, call_id=call_id, session_id=resolved_session,
                    tool_source=tool_source,
                )
            )

    async def _after_admitted_tool(
        self,
        name: str,
        tool_input: Mapping[str, Any],
        result: Any,
        *,
        call_id: str,
        normalized: bool = False,
        tool_source: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        with tool_executed():
            if self._task_closed:
                raise AwError("source_session_closed")
            task = self.task
            if task is None or not self._observe_after(name):
                return skipped_tool_decision(self, "tool.after", tool_source)
            resolved_session = self._session_identity(session_id)
            tool_name = validate_identity(name)
            resolved_call = validate_identity(call_id)
            snapshot = snapshot_tool_input(tool_input)
            decision = await task.emit(
                "tool.after",
                {
                    "session_id": resolved_session,
                    "call_id": resolved_call,
                    "name": tool_name,
                    "input": snapshot,
                    "result": result if normalized else normalize_json(result),
                    **({"aw_tool_source": tool_source} if tool_source is not None else {}),
                },
            )
            if decision["decision"] in ("withhold", "block"):
                error = SourceResultWithheld if decision["decision"] == "withhold" else SourceDenied
                raise error(
                    "tool.after",
                    session_id=resolved_session,
                    call_id=resolved_call,
                    tool_name=tool_name,
                )
            return decision

    def wrap_input(
        self,
        fn: Callable[..., Any],
        *,
        extract_text: Callable[..., str] | None = None,
        extract_turn_id: Callable[..., str | None] | None = None,
        snapshot_arg: Callable[[Any], Any] | None = None,
    ) -> Callable[..., Any]:
        """Wrap a non-blocking sync/async callable or async generator behind input.submit."""
        if not callable(fn):
            raise AwError("source_callable_required")
        text_extractor = default_extract_text if extract_text is None else extract_text

        async def admit_call(
            args: tuple[Any, ...], kwargs: dict[str, Any]
        ) -> tuple[tuple[Any, ...], dict[str, Any]]:
            args, kwargs = isolate_call_args(args, kwargs, snapshot_arg)
            text = text_extractor(*args, **kwargs)
            turn_id = extract_turn_id(*args, **kwargs) if extract_turn_id is not None else None
            await self.submit(text, turn_id=turn_id)
            self._require_open()
            if text_extractor(*args, **kwargs) != text:
                raise AwError("source_input_mutated")
            return args, kwargs

        if inspect.isasyncgenfunction(fn):

            @functools.wraps(fn)
            async def wrapped_stream(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
                call_args, call_kwargs = await admit_call(args, kwargs)
                self._require_open()
                stream = ActiveStream(fn(*call_args, **call_kwargs))
                self._active_streams.add(stream)
                try:
                    while True:
                        self._require_open()
                        try:
                            item = await stream.read()
                        except StopAsyncIteration:
                            self._require_open()
                            break
                        self._require_open()
                        yield item
                finally:
                    try:
                        await stream.close()
                    finally:
                        if stream.closing is not None and stream.closing.done():
                            self._active_streams.discard(stream)

            setattr(wrapped_stream, _INSTRUMENTED_ATTR, True)
            return wrapped_stream

        @functools.wraps(fn)
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            call_args, call_kwargs = await admit_call(args, kwargs)
            return await self._run_admitted_call(lambda: fn(*call_args, **call_kwargs))

        setattr(wrapped, _INSTRUMENTED_ATTR, True)
        return wrapped

    def wrap_tool(
        self,
        fn: Callable[..., Any],
        *,
        name: str | None = None,
        extract_input: Callable[..., Mapping[str, Any]] | None = None,
        apply_input: Callable[[dict[str, Any], tuple[Any, ...], dict[str, Any]], Any] | None = None,
        extract_call_id: Callable[..., str | None] | None = None,
        extract_result: Callable[[Any], Any] | None = None,
        apply_result: Callable[[Any, Any], Any] | None = None,
        snapshot_arg: Callable[[Any], Any] | None = None,
        snapshot_result: Callable[[Any], Any] | None = None,
        max_stream_items: int = DEFAULT_MAX_STREAM_ITEMS,
        max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
        buffer_stream: bool = False,
    ) -> Callable[..., Any]:
        """Wrap a non-blocking sync/async tool or async generator behind tool.before/after."""
        return build_tool_wrapper(
            self,
            fn,
            name=name,
            extract_input=extract_input,
            apply_input=apply_input,
            extract_call_id=extract_call_id,
            extract_result=extract_result,
            apply_result=apply_result,
            snapshot_arg=snapshot_arg,
            snapshot_result=snapshot_result,
            max_stream_items=max_stream_items,
            max_stream_bytes=max_stream_bytes,
            buffer_stream=buffer_stream,
            instrumented_attr=_INSTRUMENTED_ATTR,
        )

    def instrument(
        self,
        target: Any,
        *,
        input_methods: Iterable[str] | Mapping[str, Mapping[str, Any]] = (),
        tool_methods: Iterable[str] | Mapping[str, str | Mapping[str, Any]] = (),
        snapshot_arg: Callable[[Any], Any] | None = None,
    ) -> Instrumentation:
        """Patch methods until restored, with a default snapshot callback for their arguments."""
        self._require_open()
        input_spec, tool_spec = instrumentation_specs(input_methods, tool_methods)
        if tool_spec and self._source.instance.tool_sources is not None:
            raise AwError("sdk_tool_sources_unsupported")
        patched: list[tuple[Any, str, str, Any, Any]] = []
        try:
            for attr, opts in input_spec.items():
                patched.append(
                    patch_method(
                        target,
                        attr,
                        self.wrap_input,
                        {"snapshot_arg": snapshot_arg, **opts},
                        _INSTRUMENTED_ATTR,
                    )
                )
            for attr, opts in tool_spec.items():
                patched.append(
                    patch_method(
                        target,
                        attr,
                        self.wrap_tool,
                        {"name": attr, "snapshot_arg": snapshot_arg, **opts},
                        _INSTRUMENTED_ATTR,
                    )
                )
        except BaseException:
            Instrumentation(patched).restore()
            raise
        handle = Instrumentation(patched)
        self._instrumentations.append(handle)
        return handle

    async def close(self, *, timeout_ms: int | None = None) -> None:
        """Drain admitted work, restore patches and release the Task."""
        budget_ms = self.admission.timeout_ms if timeout_ms is None else timeout_ms
        if type(budget_ms) is not int or not 100 <= budget_ms <= 60000:
            raise AwError("invalid_attach_timeout")
        self.closed = True
        if self._closing is None:
            self._closing = asyncio.create_task(self._drain())
        done, _ = await asyncio.wait({self._closing}, timeout=budget_ms / 1000)
        if not done:
            raise AwError("source_close_pending")
        error = self._closing.result()
        if error is not None:
            raise error

    async def _drain(self) -> BaseException | None:
        errors: list[BaseException] = []
        while self._active_streams or self._active_calls:
            streams = list(self._active_streams)
            self._active_streams.clear()
            results = await asyncio.gather(
                *(stream.close() for stream in streams), return_exceptions=True
            )
            errors.extend(result for result in results if isinstance(result, BaseException))
            if self._active_calls:
                await asyncio.gather(*self._active_calls)
        handles = list(reversed(self._instrumentations))
        self._instrumentations.clear()
        for handle in handles:
            try:
                handle.restore()
            except BaseException as error:
                errors.append(error)
        self._task_closed = True
        try:
            await self.admission.close()
        except BaseException as error:
            errors.append(error)
        self._source._sessions.discard(self)
        if errors and self._source._closed and self._source._drain_error is None:
            self._source._drain_error = errors[0]
        return errors[0] if errors else None

    async def __aenter__(self) -> "SourceSession":
        if self._source.instance.reloadable or self._source.instance.tool_sources is not None:
            try:
                await self.prepare()
            except BaseException:
                # Python skips __aexit__ when entry fails or is cancelled.
                await self.close()
                raise
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()


class LanguageSource:
    """Framework-free Hook Source runtime for arbitrary Python agents."""

    def __init__(self, instance: Instance, *, owns_instance: bool = False) -> None:
        caps = instance.capabilities
        if caps.get("adapter") != "sdk" or caps.get("version") != SOURCE_PROTOCOL:
            raise AwError("semantic_profile_required")
        self.instance = instance
        self._owns_instance = owns_instance
        self._sessions: set[SourceSession] = set()
        self._closed = False
        self._drain_error: BaseException | None = None

    @classmethod
    def create(
        cls,
        *,
        endpoint: str,
        target: str,
        availability: str = "required",
        on_approval_requested: Callable | None = None,
        reloadable: bool = False,
        native_tool_hooks: dict[str, dict[str, Any]] | None = None,
        events: Iterable[str] | None = None,
        replace_input: bool = False,
        replace_result: bool = False,
        withhold_result: bool = False,
        cwd: str | None = None,
        environment: dict[str, str] | None = None,
        config: str | None = None,
        timeout_ms: int = _UNSET,
        reconnect_ms: int = 1000,
    ) -> "LanguageSource":
        """Create an owned sdk/application Instance with canonical route confirmation."""
        capabilities = source_capabilities(
            DEFAULT_EVENTS if events is None else events,
            on_approval_requested=on_approval_requested,
            replace_input=replace_input,
            replace_result=replace_result,
            withhold_result=withhold_result,
        )
        instance = Instance(
            reloadable=reloadable,
            on_approval_requested=source_presenter(capabilities, on_approval_requested),
            endpoint=endpoint,
            target=target,
            capabilities=capabilities,
            availability=availability,
            install=lambda routes: confirm_source_routes(capabilities, routes),
            cwd=cwd,
            environment=environment,
            config=config,
            reconnect_ms=reconnect_ms,
            **(
                {"_prepare_timeout_ms": 5000} if timeout_ms is _UNSET else {"timeout_ms": timeout_ms}
            ),
        )
        if native_tool_hooks is not None:
            if reloadable or availability != "required":
                raise AwError("sdk_tool_sources_unsupported")
            instance.tool_sources = tool_sources(capabilities, native_tool_hooks)
        return cls(instance, owns_instance=True)

    async def connect(self) -> bool:
        return await self.instance.connect()

    def start(self) -> None:
        self.instance.start()

    def listen(self, *, automatic: bool = False) -> None:
        self.instance.listen(automatic=automatic)

    async def stop(self) -> None:
        await self.instance.stop()

    def session(
        self,
        session_id: str | None = None,
        *,
        events: Iterable[str] | None = None,
        timeout_ms: int = 5000,
        cwd: str | None = None,
        environment: dict[str, str] | None = None,
    ) -> SourceSession:
        """Open a per-request SourceSession sharing this Instance."""
        return SourceSession(
            self,
            session_id=session_id,
            events=events,
            timeout_ms=timeout_ms,
            cwd=cwd,
            environment=environment,
        )

    async def close(
        self, *, close_instance: bool | None = None, timeout_ms: int | None = None
    ) -> None:
        """Close active sessions and optionally close the underlying Instance."""
        if timeout_ms is not None and (
            type(timeout_ms) is not int or not 100 <= timeout_ms <= 60000
        ):
            raise AwError("invalid_attach_timeout")
        self._closed = True
        errors: list[BaseException] = []
        active = list(self._sessions)
        for session in active:
            session.closed = True
        if active:
            results = await asyncio.gather(
                *(session.close(timeout_ms=timeout_ms) for session in active),
                return_exceptions=True,
            )
            errors.extend(result for result in results if isinstance(result, BaseException))
        should_close = self._owns_instance if close_instance is None else close_instance

        def is_pending(err: BaseException) -> bool:
            return isinstance(err, AwError) and err.code == "source_close_pending"

        if self._sessions:
            for error in errors:
                if is_pending(error):
                    raise error
        else:
            errors = [error for error in errors if not is_pending(error)]
            if should_close:
                try:
                    await self.instance.close()
                except BaseException as error:
                    errors.append(error)
        if errors:
            raise errors[0]
        if self._drain_error is not None:
            raise self._drain_error

    async def __aenter__(self) -> "LanguageSource":
        await self.connect()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()
