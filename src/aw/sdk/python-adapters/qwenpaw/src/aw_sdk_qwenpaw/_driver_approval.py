"""Resolve native Driver requests through the reply that is executing the tool."""

import asyncio
from contextvars import ContextVar
from copy import deepcopy
import time

from aw_sdk import AwError
from qwenpaw.app.approvals import (
    ApprovalActor,
    ApprovalIdentityPolicy,
    ApprovalService,
    get_approval_service,
)
from qwenpaw.security.tool_guard.approval import ApprovalDecision

current = ContextVar("aw_qwenpaw_driver_call", default=None)


def actor(context):
    fields = {key: context.get(key) for key in ("session_id", "user_id", "channel", "agent_id")}
    fields["root_session_id"] = context.get("root_session_id") or fields["session_id"]
    if not all(isinstance(value, str) and value.strip() for value in fields.values()):
        raise AwError("qwenpaw_requester_missing")
    return ApprovalActor(**fields)


def install():
    """Keep managed requests out of the registry enumerated by Console and channels."""
    service = get_approval_service()
    managed = ApprovalService()
    original = service.create_pending_summary
    if getattr(original, "_aw_qwenpaw", False):
        raise AwError("qwenpaw_approval_dispatcher_already_installed")

    async def create(**fields):
        approval_call = current.get()
        if approval_call is None or fields["summary"].source_type != "driver_policy":
            return await original(**fields)
        call = approval_call()
        call.verify()
        expected = call.tool._capability
        extra = fields["extra"]
        operation = extra["driver"]
        if (
            actor(fields) != call.actor
            or fields["owner_agent_id"] != call.owner_agent_id
            or operation["protocol"] != "mcp"
            or operation["name"] != expected.driver_name
            or operation["operation"] != expected.action
            or operation["extras"]["tool_name"] != expected.name
            or extra["tool_call"]["id"] not in ("", call.identifier)
            or call.prompted
        ):
            raise AwError("qwenpaw_driver_request_mismatch")
        call.check_arguments(operation["extras"]["arguments"])
        call.prompted = True
        # The native pending record outlives this coroutine. Its display data
        # must never share mutable arguments with the subsequent MCP call.
        displayed = deepcopy(operation["extras"])
        fields["extra"] = {
            **extra,
            "driver": {**operation, "extras": displayed},
            "tool_call": {**extra["tool_call"], "id": call.identifier, "input": displayed},
        }
        # Keep the requester's channel for native identity checks. Only the
        # AW presenter should notify, including for a spawned child.
        fields["extra"].pop("_channel_instance", None)
        fields["extra"].pop("_spawn_subagent", None)
        fields["identity_policy"] = ApprovalIdentityPolicy.EXACT_REQUESTER
        pending = await managed.create_pending_summary(**fields)
        review = asyncio.create_task(
            call.middleware.evaluate(
                "permission.request",
                call.agent,
                call.call,
                call,
                reason=pending.result_summary,
            )
        )
        try:
            remaining = max(0, pending.created_at + pending.timeout_seconds - time.time())
            done, _ = await asyncio.wait(
                (review, pending.future), timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                await managed.resolve_request(pending.request_id, ApprovalDecision.TIMEOUT)
            if pending.future.done():
                if pending.future.result() == ApprovalDecision.APPROVED:
                    raise AwError("qwenpaw_native_approval_settled")
                return pending
            allowed = review.result()
            call.verify()
            call.check_arguments(operation["extras"]["arguments"])
            call.check_arguments(pending.extra["driver"]["extras"]["arguments"])
            decision = ApprovalDecision.APPROVED if allowed else ApprovalDecision.DENIED
            resolved = await managed.resolve_request(pending.request_id, decision, actor=call.actor)
            if (
                resolved is None
                and pending.future.done()
                and pending.future.result() != ApprovalDecision.APPROVED
            ):
                return pending
            if resolved is not pending:
                raise AwError("qwenpaw_native_approval_settled")
            return pending
        finally:
            review.cancel()
            await asyncio.gather(review, return_exceptions=True)
            if not pending.future.done():
                await managed.resolve_request(
                    pending.request_id, ApprovalDecision.DENIED, actor=call.actor
                )

    # A known ID can still be vetoed. Only the presenter can grant it.
    get = service.get_request
    resolve = service.resolve_request

    async def lookup(request_id):
        return await get(request_id) or await managed.get_request(request_id)

    async def decide(request_id, decision, *args, **kwargs):
        if await managed.get_request(request_id) is None:
            return await resolve(request_id, decision, *args, **kwargs)
        if decision == ApprovalDecision.APPROVED:
            return None
        return await managed.resolve_request(request_id, decision, *args, **kwargs)

    def cancel_both(public, private):
        async def cancel(*args, **kwargs):
            return await public(*args, **kwargs) + await private(*args, **kwargs)

        return cancel

    create._aw_qwenpaw = True
    overrides = dict(create_pending_summary=create, get_request=lookup, resolve_request=decide)
    for name in ("cancel_all_pending_by_root_session", "cancel_stale_pending_for_tool_call"):
        overrides[name] = cancel_both(getattr(service, name), getattr(managed, name))
    previous = {name: vars(service)[name] for name in overrides if name in vars(service)}
    vars(service).update(overrides)

    def remove():
        for name, method in overrides.items():
            if getattr(service, name) is method:
                if name in previous:
                    setattr(service, name, previous[name])
                else:
                    delattr(service, name)

    return remove
