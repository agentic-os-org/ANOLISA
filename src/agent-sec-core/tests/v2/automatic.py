"""Public Policy operations and observation of their derived assignments."""

import json
import time


def file_rule(path, agent_type="cosh"):
    return (
        'forbid(principal, action == SecCore::Action::"file.read", resource is SecCore::File) '
        f"when {{ principal has agentType && principal.agentType == {json.dumps(agent_type)} }} "
        f"when {{ resource.path == {json.dumps(str(path))} }};\n"
    )


def wait_scope(request, policy, *, process_name=None):
    deadline = time.monotonic() + 30
    while True:
        items = request("scope", "list")["items"]
        for scope in items:
            matcher = scope["selector"].get("match", {})
            if process_name is not None and matcher.get("processName") != process_name:
                continue
            if scope["status"] == "ACTIVE" and any(
                snapshot["policyId"] == policy["policyId"]
                and snapshot["revision"] == policy["revision"]
                for snapshot in scope["policySnapshots"]
            ):
                return scope
        assert (
            time.monotonic() < deadline
        ), f"no serving Scope for {policy['policyId']}: {items}"
        time.sleep(0.05)


def withdraw(request, policy):
    return request(
        "policy",
        "delete",
        "--policy-id",
        policy["policyId"],
        "--revision",
        str(policy["revision"]),
    )


def wait_withdrawn(request, scope_id):
    deadline = time.monotonic() + 30
    while any(
        scope["scopeId"] == scope_id for scope in request("scope", "list")["items"]
    ):
        assert time.monotonic() < deadline, f"Scope cleanup stalled: {scope_id}"
        time.sleep(0.05)
