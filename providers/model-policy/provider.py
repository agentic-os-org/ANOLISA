"""Example AW Provider that admits exact model names per API family."""

import json
import sys

PROTOCOL = "aw-provider/v1alpha2"
APIS = {"responses", "anthropic-messages", "chat-completions"}
OPERATION = {"name": "check", "events": ["model.before_request"], "effects": ["observe", "block"]}


def handle(request: dict) -> dict:
    if request["api_version"] != PROTOCOL:
        return {"status": "error", "error_code": "model_policy.protocol"}
    if request["method"] == "describe":
        return {"operations": [OPERATION]}

    config = request.get("config", {})
    allow = config.get("allow")
    if (
        set(config) != {"allow"} or not isinstance(allow, dict) or not allow
        or not allow.keys() <= APIS
        or any(
            not isinstance(models, list)
            or not all(isinstance(name, str) and name.strip() for name in models)
            for models in allow.values()
        )
    ):
        return {"status": "error", "error_code": "model_policy.config"}
    if request["method"] == "validate_config":
        return {}
    if (
        request["method"] != "invoke" or request["operation"] != OPERATION["name"]
        or request["event"]["name"] not in OPERATION["events"]
    ):
        return {"status": "error", "error_code": "model_policy.unsupported"}

    attempt = request["event"]["model_request"]
    denied = attempt["model"] not in allow.get(attempt["api"], [])
    # A denial is only expressible through `block`, so require that admission
    # then. An allowed request returns no effect and must also run under an
    # observe-only step, which admits `observe` alone.
    if denied and "block" not in request["allowed_effects"]:
        return {"status": "error", "error_code": "model_policy.unsupported"}
    effects = [{"type": "block", "reason_code": "policy_denied"}] if denied else []
    return {"input_digest": request["input_digest"], "effects": effects}


if __name__ == "__main__":
    message = json.load(sys.stdin)
    result = {"api_version": PROTOCOL, "request_id": message["request_id"], "status": "ok"}
    result.update(handle(message))
    print(json.dumps(result))
