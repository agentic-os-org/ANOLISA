"""Single-use AW/ACP v1 projection and authenticated presenter delivery."""

import asyncio
import inspect
import json
import re
from collections.abc import Callable
from contextvars import copy_context
from copy import deepcopy
from decimal import Decimal
from threading import Event, Thread
from typing import Any

from aw_sdk._source_helpers import reply_directive
from aw_sdk.transport import AwError, rpc

VERSION = "aw-approval/v1alpha1"


def to_acp_permission_request(request: dict) -> dict:
    call = request["toolCall"]
    scope = {"cwd": call["cwd"]}
    for source, key in (
        (call, "nativeName"),
        (call, "requestedPermissions"),
        (request, "reasonCode"),
        (request, "reason"),
    ):
        if key in source:
            scope[key] = source[key]
    snapshot = call["rawInputJson"]
    text = "Approval scope\n" + json.dumps(
        scope, indent=2, ensure_ascii=False, sort_keys=True
    )
    tool = {
        "toolCallId": call["toolCallId"],
        "title": call["name"],
        "rawInput": json.loads(snapshot, parse_float=Decimal),
        "content": [
            {
                "type": "content",
                "content": {
                    "type": "text",
                    "text": text + "\n\nTool input (JSON)\n" + snapshot,
                },
            }
        ],
    }
    if call["cwd"] is not None:
        tool["locations"] = [{"path": call["cwd"]}]
    return {
        "sessionId": request["sessionId"],
        "toolCall": tool,
        "options": [
            {"optionId": "allow-once", "kind": "allow_once", "name": "Allow once"},
            {"optionId": "reject-once", "kind": "reject_once", "name": "Reject once"},
        ],
    }


class SingleUseAcpOptions:
    def __init__(self, choices: dict[str, str]) -> None:
        self._choices = choices

    @classmethod
    def from_native(cls, options: list[dict]) -> "SingleUseAcpOptions":
        if not isinstance(options, list):
            raise AwError("invalid_acp_permission")
        seen, choices = set(), {}
        for option in options:
            if not isinstance(option, dict):
                raise AwError("invalid_acp_permission")
            key, kind = option.get("optionId"), option.get("kind")
            if (
                not isinstance(key, str)
                or not isinstance(option.get("name"), str)
                or key in seen
            ):
                raise AwError("invalid_acp_permission")
            seen.add(key)
            if kind in ("allow_always", "reject_always"):
                continue
            if kind not in ("allow_once", "reject_once") or kind in choices:
                raise AwError("invalid_acp_permission")
            choices[kind] = key
        if len(choices) != 2:
            raise AwError("invalid_acp_permission")
        return cls(choices)

    def response(self, decision: str) -> dict:
        if decision == "cancelled":
            return {"outcome": {"outcome": "cancelled"}}
        if decision not in self._choices:
            raise AwError("invalid_acp_permission")
        return {"outcome": {"outcome": "selected", "optionId": self._choices[decision]}}


def resolve_acp_permission_response(
    request_id: str, offered_options: list[dict], response: Any
) -> dict:
    if (
        not isinstance(request_id, str)
        or not re.fullmatch(r"[!-~]{1,128}", request_id)
        or not isinstance(offered_options, list)
        or len(offered_options) != 2
        or not isinstance(response, dict)
        or set(response) - {"outcome", "_meta"}
    ):
        raise AwError("invalid_acp_permission")
    options = SingleUseAcpOptions.from_native(offered_options)
    body = response.get("outcome")
    if isinstance(body, dict):
        for decision in ("cancelled", "allow_once", "reject_once"):
            if {k: v for k, v in body.items() if k != "_meta"} == options.response(
                decision
            )["outcome"]:
                return {
                    "version": VERSION,
                    "requestId": request_id,
                    "decision": decision,
                }
    raise AwError("invalid_acp_permission")


async def _present_sync(
    callback: Callable, request: dict, cancel: Event, slots: asyncio.BoundedSemaphore
) -> Any:
    # A presenter can ignore cancellation. Keep it out of the loop's executor,
    # which asyncio.run() joins during shutdown.
    loop = asyncio.get_running_loop()
    response = loop.create_future()

    def deliver(value: Any, error: BaseException | None) -> None:
        if response.done():
            if inspect.iscoroutine(value):
                value.close()
        elif error is None:
            response.set_result(value)
        elif isinstance(error, StopIteration):
            response.set_exception(
                RuntimeError("approval presenter raised StopIteration")
            )
        else:
            response.set_exception(error)

    def run() -> None:
        try:
            value, error = callback(request, cancel), None
        except BaseException as exc:  # noqa: BLE001 - Relay to the loop.
            value, error = None, exc
        finally:
            # Only the callback's return frees capacity, even if its waiter left.
            try:
                loop.call_soon_threadsafe(slots.release)
                loop.call_soon_threadsafe(deliver, value, error)
            except RuntimeError:
                # The application can close its loop before a cancelled prompt returns.
                if inspect.iscoroutine(value):
                    value.close()

    await slots.acquire()
    try:
        Thread(target=copy_context().run, args=(run,), daemon=True).start()
    except RuntimeError:
        slots.release()  # No worker started.
        raise
    try:
        return await response
    except asyncio.CancelledError:
        # Cancellation can race with delivery of a coroutine before we await it.
        if not response.cancelled() and response.exception() is None:
            value = response.result()
            if inspect.iscoroutine(value):
                value.close()
        raise


async def present_approvals(
    endpoint: str, identity: dict, instance_id: str, callback: Callable
) -> None:
    await _present_approvals(
        endpoint, identity, instance_id, callback, _presenter_slots()
    )


def _presenter_slots() -> asyncio.BoundedSemaphore:
    # Synchronous callbacks can outlive a polling session after stop or reconnect.
    return asyncio.BoundedSemaphore(4)


async def _present_approvals(
    endpoint: str,
    identity: dict,
    instance_id: str,
    callback: Callable,
    slots: asyncio.BoundedSemaphore,
) -> None:
    active = {}
    asynchronous = inspect.iscoroutinefunction(callback) or (
        callable(callback) and inspect.iscoroutinefunction(getattr(callback, "__call__", None))
    )

    async def call(method: str, **fields: Any) -> dict:
        result = await rpc(
            endpoint,
            identity,
            {"method": method, "instance_id": instance_id, **fields},
            2000,
        )
        return result["result"]

    async def respond(request: dict, cancel: Event | asyncio.Event) -> None:
        key = request["requestId"]
        try:
            try:
                if asynchronous:
                    response = await callback(request, cancel)
                else:
                    response = await _present_sync(callback, request, cancel, slots)
                    if inspect.isawaitable(response):
                        response = await response
                if isinstance(response, str):
                    response = {
                        "version": VERSION,
                        "requestId": key,
                        "decision": response,
                    }
                if (
                    response["requestId"] != key
                    or response["version"] != VERSION
                    or response["decision"]
                    not in ("allow_once", "reject_once", "cancelled")
                ):
                    raise ValueError("invalid approval response")
            except Exception:
                response = {
                    "version": VERSION,
                    "requestId": key,
                    "decision": "cancelled",
                }
            if not cancel.is_set():
                await call("approval_reply", response=response)
        except AwError:
            cancel.set()
        finally:
            active.pop(key, None)

    backoff = 0.04
    try:
        while True:
            try:
                result = await call("approval_next", active=list(active))
                backoff = 0.04
            except AwError as error:
                if error.code not in {"ETIMEDOUT", "ECONNRESET", "EPIPE", "connection_limit"}:
                    raise
                await asyncio.sleep(backoff)
                backoff = min(0.5, 2 * backoff)
                continue
            for key in result["cancelled"]:
                if key in active:
                    active[key][0].set()
                    active[key][1].cancel()
            if (request := result["request"]) and request["requestId"] not in active:
                cancel = asyncio.Event() if asynchronous else Event()
                active[request["requestId"]] = (
                    cancel,
                    asyncio.create_task(respond(request, cancel)),
                )
            await asyncio.sleep(0.04)
    finally:
        tasks = []
        for key, (cancel, task) in active.items():
            tasks.append(
                call(
                    "approval_reply",
                    response={
                        "version": VERSION,
                        "requestId": key,
                        "decision": "cancelled",
                    },
                )
            )
            cancel.set()
            tasks.append(task)
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def presenter_capabilities(capabilities: dict, on_approval_requested: Callable | None) -> dict:
    """Bind the SDK capability offer to its installed callback."""
    result = deepcopy(capabilities)
    if on_approval_requested is not None and not callable(on_approval_requested):
        raise AwError("approval_presenter_required")
    infer = (
        on_approval_requested
        and capabilities["adapter"] == "sdk"
        and not any("ask" in effects for effects in capabilities["events"].values())
    )
    if infer:
        result["events"].setdefault(
            "permission.request", ["observe", "block"]
        )
    for event, effects in result.get("events", {}).items():
        if (
            infer
            and event in ("tool.before", "permission.request")
            and "ask" not in effects
        ):
            effects.append("ask")
        if "ask" in effects and not on_approval_requested:
            raise AwError("approval_presenter_required")
    return result


async def poll_approval(
    call: Callable, instance_id: str, result: dict, payload: dict, check_snapshot: Callable | None
) -> tuple[int, bytes, bytes, dict | None]:
    """Wait for a single decision while the caller still holds the original input."""
    op = {
        "method": "approval_poll",
        "instance_id": instance_id,
        "request_id": result["approval_pending"],
        "event_id": result["event_id"],
        "raw_input_json": payload["raw_input_json"],
        "cwd": payload["cwd"],
    }
    while True:
        await asyncio.sleep(0.04)
        if check_snapshot:
            check_snapshot()
        result = await call(op, 2000)
        if not result or result.get("approval_pending") != op["request_id"]:
            break
    if result and result.get("decision") == "allow_once":
        if check_snapshot:
            check_snapshot()
        return 0, b"", b"", reply_directive(result)
    if result and result.get("decision") == "block":
        return 2, b"", b"", {"reason_code": result["reason_code"]}
    raise AwError("approval_closed")
