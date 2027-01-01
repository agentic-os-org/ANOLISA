"""Normalize payloads, isolate arguments and wrap source inputs."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator as AsyncIteratorABC
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import copy_context
from copy import deepcopy
from decimal import Decimal
import functools
import hashlib
import inspect
import json
import math
from pathlib import Path
from typing import Any, AsyncGenerator, AsyncIterator, Callable, Iterable, Iterator, Mapping
from uuid import uuid4

from aw_sdk.transport import AwError

_MAX_DEPTH = 32


def validate_identity(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 512:
        raise AwError("source_invalid_identity")
    return value


def compaction_fields(
    trigger: str, operation_id: str | None, context_revision: str | None, turn_id: str | None
) -> dict[str, Any]:
    if trigger not in ("manual", "automatic", "unknown"):
        raise AwError("invalid_compaction_trigger")
    compaction = {
        "id": str(uuid4()) if operation_id is None else validate_identity(operation_id),
        "trigger": trigger,
    }
    if context_revision is not None:
        compaction["context_revision"] = validate_identity(context_revision)
    fields: dict[str, Any] = {"compaction": compaction}
    if turn_id is not None:
        fields["turn_id"] = validate_identity(turn_id)
    return fields


def matches_tool(selectors: list[str], name: str, native_name: str | None = None) -> bool:
    if native_name is None:
        native_name = name
    return any(
        (
            selector in ("native:sdk:*", f"native:sdk:{native_name}")
            if selector.startswith("native:")
            else selector in ("*", name)
        )
        for selector in selectors
    )


def model_request_fields(
    request_id: str, attempt: int, model: str, api: str, body: bytes, turn_id: str | None,
) -> dict[str, Any]:
    """Keep the immutable HTTP body local to the sender."""
    if (
        type(attempt) is not int or not 1 <= attempt <= 2**53 - 1
        or api not in ("responses", "chat-completions", "anthropic-messages")
        or not isinstance(body, bytes)
    ):
        raise AwError("invalid_model_request")
    fields: dict[str, Any] = {"model_request": {
        "request_id": validate_identity(request_id),
        "attempt": attempt,
        "model": validate_identity(model),
        "api": api,
        "body_sha256": hashlib.sha256(body).hexdigest(),
    }}
    if turn_id is not None:
        fields["turn_id"] = validate_identity(turn_id)
    return fields


def callback_response(result: dict) -> tuple[int, bytes, bytes, Any]:
    """Validate both byte streams before exposing a native or semantic reply."""
    if type(result.get("code")) is not int or result["code"] not in (0, 2):
        raise AwError("invalid_callback_response")
    outputs = []
    for key in ("stdout", "stderr"):
        value = result.get(key)
        if (
            not isinstance(value, list)
            or len(value) > 1024 * 1024
            or any(type(n) is not int or not 0 <= n <= 255 for n in value)
        ):
            raise AwError("invalid_callback_response")
        outputs.append(bytes(value))
    return result["code"], outputs[0], outputs[1], reply_directive(result)


def reply_directive(result: dict) -> Any:
    directive = result.get("directive")
    if "replacement_json" in result:
        if not isinstance(directive, dict) or directive.get("type") != "replace_input":
            raise AwError("invalid_callback_response")
        return {**directive, "input_json": result["replacement_json"]}
    return directive


def parse_sdk_directive(event: str, directive: Any, string_binding: bool) -> tuple[str, Any]:
    if directive is None:
        return ("none", None)
    if not isinstance(directive, dict):
        raise AwError("invalid_callback_response")
    kind = directive.get("type")
    if event == "tool.before" and kind == "replace_input" and set(directive) in ({"type", "input"}, {"type", "input", "input_json"}):
        updated = directive["input"]
        if not isinstance(updated, dict):
            raise AwError("invalid_callback_response")
        if "input_json" in directive:
            raw = directive["input_json"]
            if not isinstance(raw, str) or json.loads(raw) != updated:
                raise AwError("source_input_replace_mismatch")
            if not string_binding and json.loads(raw, parse_float=Decimal) != json.loads(
                json.dumps(updated), parse_float=Decimal
            ):
                raise AwError("source_input_not_lossless")
        return ("replace_input", updated)
    if event == "tool.after":
        if kind == "withhold_result" and set(directive) == {"type"}:
            return ("withhold", None)
        if kind == "replace_result" and set(directive) == {"type", "result"}:
            return ("replace_result", directive["result"])
    raise AwError("invalid_callback_response")


def normalize_json(value: Any, *, depth: int = 0, seen: set[int] | None = None) -> Any:
    if depth > _MAX_DEPTH:
        raise AwError("source_invalid_payload")
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise AwError("source_invalid_payload")
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    sequence = isinstance(value, (list, tuple))
    if not sequence and not isinstance(value, Mapping):
        return str(value)
    active = set() if seen is None else seen
    marker = id(value)
    if marker in active:
        raise AwError("source_invalid_payload")
    active.add(marker)
    try:
        if sequence:
            return [normalize_json(item, depth=depth + 1, seen=active) for item in value]
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise AwError("source_invalid_payload")
            normalized[key] = normalize_json(item, depth=depth + 1, seen=active)
        return normalized
    finally:
        active.discard(marker)


def is_plain_json(value: Any, *, depth: int = 0, wire_integers: bool = False) -> bool:
    if depth > _MAX_DEPTH:
        return False
    if type(value) is int:
        return not wire_integers or -(2**63) <= value < 2**64
    if value is None or type(value) in (bool, str):
        return True
    if type(value) is float:
        return math.isfinite(value)
    if type(value) is list:
        return all(is_plain_json(item, depth=depth + 1, wire_integers=wire_integers) for item in value)
    if type(value) is dict:
        return all(
            type(k) is str and is_plain_json(v, depth=depth + 1, wire_integers=wire_integers) for k, v in value.items()
        )
    return False


def default_extract_text(*args: Any, **kwargs: Any) -> str:
    for key in ("text", "prompt", "input"):
        candidate = kwargs.get(key)
        if isinstance(candidate, str):
            return candidate
    for arg in args:
        if isinstance(arg, str):
            return arg
    raise AwError("source_input_text_required")


def default_extract_input(*args: Any, **kwargs: Any) -> dict[str, Any]:
    if len(args) == 1 and not kwargs and isinstance(args[0], Mapping):
        result = normalize_json(args[0])
        if isinstance(result, dict):
            return result
    if not args and kwargs:
        return normalize_json(kwargs)
    payload: dict[str, Any] = {"args": normalize_json(list(args))}
    if kwargs:
        payload["kwargs"] = normalize_json(kwargs)
    return payload


def snapshot_tool_input(raw: Any) -> dict[str, Any]:
    normalized = normalize_json(raw)
    if not isinstance(normalized, dict):
        raise AwError("source_tool_input_object_required")
    return normalized


def isolate_call_args(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    snapshot_arg: Callable[[Any], Any] | None,
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """Detach positional and keyword arguments before extracting checked input."""
    detached_args = tuple(snapshot_input_arg(arg, snapshot_arg) for arg in args)
    detached_kwargs = {k: snapshot_input_arg(v, snapshot_arg) for k, v in kwargs.items()}
    return detached_args, detached_kwargs


def snapshot_input_arg(value: Any, snapshot_arg: Callable[[Any], Any] | None) -> Any:
    if is_plain_json(value):
        return deepcopy(value)
    if type(value) in (float, complex):
        return value
    if snapshot_arg is not None:
        copy = snapshot_arg(value)
        # CPython can reuse the empty bytes singleton even for an explicit copy.
        if copy is not value or (
            type(value) is bytes and not value and type(copy) is bytes
        ):
            return copy
    raise AwError("source_input_snapshot_required")


def capture_tool_args(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    snapshot_arg: Callable[[Any], Any] | None,
) -> tuple[tuple[Any, ...], dict[str, Any], Exception | None]:
    """Keep opaque arguments for a possible selector miss and isolate the rest."""
    failure = None

    def capture(value: Any) -> Any:
        nonlocal failure
        try:
            return snapshot_input_arg(value, snapshot_arg)
        except Exception as error:
            if failure is None:
                failure = error
            return value

    call_args = tuple(capture(arg) for arg in args)
    call_kwargs = {key: capture(value) for key, value in kwargs.items()}
    return call_args, call_kwargs, failure


def snapshot_stream_chunk(value: Any) -> Any:
    """Deep-copy plain JSON chunks while preserving native objects for extract_result."""
    return deepcopy(value) if is_plain_json(value) else value


def find_class_descriptor(target: Any, attr: str) -> Any:
    for cls in type(target).__mro__:
        if attr in cls.__dict__:
            return cls.__dict__[attr]
    return None


def is_slot_descriptor(descriptor: Any) -> bool:
    return type(descriptor).__name__ == "member_descriptor"


def instrumentation_specs(
    input_methods: Iterable[str] | Mapping[str, Mapping[str, Any]],
    tool_methods: Iterable[str] | Mapping[str, str | Mapping[str, Any]],
) -> tuple[dict[str, Mapping[str, Any]], dict[str, dict[str, Any]]]:
    input_spec = (
        dict(input_methods)
        if isinstance(input_methods, Mapping)
        else {name: {} for name in input_methods}
    )
    tool_spec: dict[str, dict[str, Any]] = {}
    if isinstance(tool_methods, Mapping):
        for attr, spec in tool_methods.items():
            tool_spec[attr] = {"name": spec} if isinstance(spec, str) else dict(spec)
    else:
        for attr in tool_methods:
            tool_spec[attr] = {}
    if set(input_spec) & set(tool_spec):
        raise AwError("source_method_conflict")
    return input_spec, tool_spec


class Instrumentation:
    """Reversible handle for methods patched on a Python object."""

    def __init__(self, entries: list[tuple[Any, str, str, Any, Any]]) -> None:
        self._entries = entries
        self.restored = False

    def restore(self) -> None:
        """Restore all patched attributes idempotently, attempting every entry."""
        if self.restored:
            return
        self.restored = True
        errors: list[BaseException] = []
        for target, attr, storage, original, wrapper in reversed(self._entries):
            try:
                current = (
                    target.__dict__.get(attr) if storage == "dict" else getattr(target, attr, None)
                )
                if current is not wrapper:
                    continue
                if storage in ("dict", "slot"):
                    setattr(target, attr, original)
                else:
                    delattr(target, attr)
            except BaseException as error:
                errors.append(error)
        if errors:
            raise errors[0]

    def __enter__(self) -> "Instrumentation":
        return self

    def __exit__(self, *_: Any) -> None:
        self.restore()

    async def __aenter__(self) -> "Instrumentation":
        return self

    async def __aexit__(self, *_: Any) -> None:
        self.restore()


def patch_method(
    target: Any,
    attr: str,
    factory: Callable[..., Any],
    opts: Mapping[str, Any],
    instrumented_attr: str,
) -> tuple[Any, str, str, Any, Any]:
    if not hasattr(target, attr):
        raise AwError("source_attribute_missing")
    bound = getattr(target, attr)
    if not callable(bound):
        raise AwError("source_callable_required")
    if getattr(bound, instrumented_attr, False):
        raise AwError("source_already_instrumented")
    class_desc = find_class_descriptor(target, attr)
    has_data_desc = class_desc is not None and (
        hasattr(class_desc, "__set__") or hasattr(class_desc, "__delete__")
    )
    obj_dict = getattr(target, "__dict__", None)
    if has_data_desc:
        if not is_slot_descriptor(class_desc):
            raise AwError("source_not_patchable")
        storage, original = "slot", bound
    elif isinstance(obj_dict, dict) and attr in obj_dict:
        storage, original = "dict", obj_dict[attr]
    elif isinstance(obj_dict, dict):
        storage, original = "inherited", bound
    else:
        raise AwError("source_not_patchable")
    wrapped = factory(bound, **opts)
    try:
        setattr(target, attr, wrapped)
    except Exception as error:
        raise AwError("source_not_patchable") from error
    if getattr(target, attr, None) is not wrapped:
        raise AwError("source_not_patchable")
    return target, attr, storage, original, wrapped


@contextmanager
def tool_executed() -> Iterator[None]:
    try:
        yield
    except BaseException as error:
        try:
            error.tool_executed = True
        except (AttributeError, TypeError):
            failure = AwError("source_result_processing_failed")
            failure.tool_executed = True
            raise failure from error
        raise


def is_lazy_result(value: Any) -> bool:
    """Return True when value is a lazy iterator, generator or async iterator."""
    return (
        inspect.isgenerator(value)
        or inspect.isasyncgen(value)
        or isinstance(value, (Iterator, AsyncIteratorABC))
    )


def close_lazy_result(value: Any) -> None:
    """Best-effort close of a synchronous generator or iterator."""
    closer = getattr(value, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:
            pass


async def aclose_lazy_result(value: Any) -> None:
    """Best-effort close of a sync or async lazy result."""
    acloser = getattr(value, "aclose", None)
    if callable(acloser):
        try:
            await acloser()
            return
        except Exception:
            return
    close_lazy_result(value)


class ActiveStream:
    """Own the native generator and cancel its read before closing it."""

    def __init__(
        self,
        stream: AsyncGenerator[Any, None],
        native_step: Callable[[], AbstractContextManager] = nullcontext,
    ) -> None:
        self.native_step = native_step
        self.stream = stream
        self.context = copy_context()
        self.pending: asyncio.Task | None = None
        self.closing: asyncio.Task | None = None

    async def _step(self, action: Callable[[], Any]) -> Any:
        # A consumer can resume the stream from a different task at each yield.
        with self.native_step():
            return await action()

    async def read(self) -> Any:
        if self.closing is not None:
            raise AwError("source_session_closed")
        self.pending = asyncio.create_task(self._step(self.stream.__anext__), context=self.context)
        try:
            result = await asyncio.shield(self.pending)
        except asyncio.CancelledError:
            # The consumer may leave before the read settles. Close owns that read.
            raise
        except BaseException:
            self.pending = None
            raise
        self.pending = None
        return result

    async def release(self, streams: set[ActiveStream]) -> None:
        """Keep interrupted closes in the session until the drain can join them."""
        try:
            await self.close()
        finally:
            if self.closing is not None and self.closing.done():
                streams.discard(self)

    async def close(self) -> None:
        if self.closing is None:
            self.closing = asyncio.create_task(self._close())
        await asyncio.shield(self.closing)

    async def _close(self) -> None:
        pending = self.pending
        cancelled = False
        if pending is not None:
            cancelled = pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await asyncio.create_task(self._step(self.stream.aclose), context=self.context)
        if pending is not None and (cancelled or self.pending is pending):
            self.pending = None
            if not pending.cancelled():
                error = pending.exception()
                if error is not None and not isinstance(error, StopAsyncIteration):
                    raise error
