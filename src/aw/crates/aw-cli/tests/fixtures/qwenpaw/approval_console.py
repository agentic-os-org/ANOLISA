"""Exercise the installed Console handlers while a Driver request is open."""

from dataclasses import replace

from aw_sdk.transport import AwError, rpc
from fastapi import HTTPException, Request
from qwenpaw.app.approvals import (
    ApprovalActor,
    ApprovalIdentityMismatchError,
    ApprovalRequestSummary,
    ApprovalService,
    get_approval_service,
)
from qwenpaw.app.routers.approval import (
    ApprovalActionRequest,
    get_approval_list,
    post_approval_approve,
    post_approval_deny,
)
from qwenpaw.app.routers.console import get_push_messages
from qwenpaw.security.tool_guard.approval import ApprovalDecision


def capture_requests(records):
    create = ApprovalService.create_pending_summary

    async def capture(service, **fields):
        pending = await create(service, **fields)
        if pending.extra.get("driver"):
            records[pending.session_id] = pending
        return pending

    return capture


async def check_driver(record, key):
    native = get_approval_service()
    assert await native.get_request(record.request_id) is record
    request = Request({"type": "http"})
    action = ApprovalActionRequest(request_id=record.request_id, session_id=key)
    actor = ApprovalActor(key, key, "user", record.channel, "default")
    try:
        await native.resolve_request(
            record.request_id,
            ApprovalDecision.DENIED,
            actor=replace(actor, session_id="other", root_session_id="other"),
        )
    except ApprovalIdentityMismatchError:
        pass
    else:
        raise AssertionError("cross-session resolution accepted")
    if key == "driver-changed":
        record.extra["driver"]["extras"]["arguments"]["value"] = 101
    elif key == "driver-veto":
        assert (await post_approval_deny(request, action)).success
    elif key == "driver-stop":
        assert await native.cancel_all_pending_by_root_session(key) == 1
    elif key == "driver-stale":
        assert await native.cancel_stale_pending_for_tool_call(key, "same-id") == 1
    elif key == "driver-allow":
        other = await native.create_pending_summary(
            session_id=key,
            root_session_id=key,
            owner_agent_id="default",
            user_id="user",
            channel="console",
            agent_id="default",
            summary=ApprovalRequestSummary(source_type="driver_policy", name="ordinary"),
        )
        for rows in (
            (await get_approval_list(request)).pending_approvals,
            (await get_approval_list(request, key)).pending_approvals,
            (await get_push_messages(key))["pending_approvals"],
        ):
            assert [row["request_id"] for row in rows] == [other.request_id], rows
        for scope in ("exact", "similar"):
            action.scope = scope
            try:
                await post_approval_approve(request, action)
            except HTTPException as error:
                assert error.status_code == 409
            else:
                raise AssertionError("Console approved a managed request")
        action.request_id = other.request_id
        assert (await post_approval_approve(request, action)).success
        assert other.future.result() == ApprovalDecision.APPROVED
        assert not record.future.done()


async def reject_duplicates(instance, prompts):
    connection = instance.connection
    for request in prompts:
        try:
            await rpc(
                instance.endpoint,
                connection["identity"],
                {
                    "method": "approval_reply",
                    "instance_id": connection["handle"]["binding"]["instance_id"],
                    "response": dict(
                        version=request["version"],
                        requestId=request["requestId"],
                        decision="allow_once",
                    ),
                },
                1000,
            )
        except AwError as error:
            assert error.code in ("approval_unknown", "approval_closed"), error.code
        else:
            raise AssertionError("duplicate reply accepted")
