"""qwencode hook protocol: host inputs, capabilities and output envelopes."""

from __future__ import annotations

from hook_utils import (
    SHELL_TOOLS,
    is_skill_file,
    is_tokenless_retrieve_command,
    skip,
    tokenless_retrieve_command_available,
    try_parse_json,
)
from result_utils import (
    ToolResult,
    content_origin,
    process_result,
    result_status,
    select_text_field,
)

recovery_available = tokenless_retrieve_command_available
is_retrieve_result = is_tokenless_retrieve_command


def post_tool_replacement_capability() -> str:
    return "none"


def prepare_input(data: dict) -> dict:
    return data


def tool_call_id(data: dict) -> str:
    return (
        data.get("tool_call_id")
        or data.get("toolCallId")
        or data.get("tool_use_id", "")
    )


def pre_tool_input(data: dict) -> tuple[str, dict | None]:
    tool_name = data.get("tool_name")
    return (tool_name if isinstance(tool_name, str) else ""), None


def pre_tool_output(arguments: dict) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "tool_input": {"command": arguments["command"]},
            "updatedInput": arguments,
        }
    }


def diagnostic_output(message: str) -> dict:
    if not message:
        return {}
    return {
        "suppressOutput": True,
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": message,
        },
    }


def response(data: dict) -> ToolResult:
    tool = data.get("tool_name", "unknown")
    if not isinstance(tool, str) or not tool:
        tool = "unknown"
    raw = data.get("tool_response", "")
    wrapper = raw if isinstance(raw, dict) else None
    if isinstance(raw, str):
        decoded = try_parse_json(raw)
        # A serialized tool payload can also use "isError" as a business field.
        if isinstance(decoded, dict) and (
            "llmContent" in decoded or "returnDisplay" in decoded
        ):
            wrapper = decoded
    value = raw
    if wrapper is not None:
        visible = wrapper.get("llmContent")
        if visible is None:
            visible = wrapper.get("returnDisplay")
        if visible is not None:
            value = visible
    if isinstance(value, str) and is_skill_file(value):
        skip()
    envelope = value
    minimum = 200
    field = None
    if tool in SHELL_TOOLS:
        if (
            tool == "Bash"
            and isinstance(envelope, dict)
            and isinstance(envelope.get("stdout"), str)
            and envelope["stdout"].startswith("diff --git ")
        ):
            field = ("stdout", envelope["stdout"])
        selected = select_text_field(envelope, ("stdout", "stderr"), minimum)
        if selected is not None and (field is None or len(selected[1]) > len(field[1])):
            field = selected
    arguments = data.get("tool_input", {})
    origin = content_origin(tool)
    can_replace = False
    command = (
        arguments.get("command")
        if origin == "command_output" and isinstance(arguments, dict)
        else None
    )
    status = result_status(
        data.get("status", ""),
        data.get("is_error") is True
        or (wrapper is not None and wrapper.get("isError") is True),
        process_result(value) if tool in SHELL_TOOLS else None,
    )
    return ToolResult(
        value,
        envelope,
        field,
        origin,
        command,
        status,
        can_replace,
        True,
    )


def response_output(data: dict, result: ToolResult, output: str, message: str) -> dict:
    return diagnostic_output(message)


def schema_input(data: dict) -> tuple[object, bool, dict]:
    request = data.get("llm_request")
    if not isinstance(request, dict):
        return None, False, {}
    config = request.get("config")
    if isinstance(config, dict) and "tools" in config:
        tools, declared = config["tools"], True
    else:
        tools, declared = request.get("tools"), "tools" in request
    visible = dict(request)
    visible.pop("tools", None)
    if isinstance(config, dict):
        visible["config"] = dict(config)
        visible["config"].pop("tools", None)
    return tools, declared, visible


def schema_output(tools: list) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "BeforeModel",
            "llm_request": {"config": {"tools": tools}},
        }
    }


def schema_missing_message(data: dict) -> str:
    if not isinstance(data.get("llm_request"), dict):
        return (
            "BeforeModel payload carries no llm_request object, so schema "
            "compression cannot find tool declarations. Passing through "
            "unchanged (warned once per session)."
        )
    return (
        "BeforeModel event carries no tool declarations at "
        "llm_request.config.tools or llm_request.tools, so schema "
        "compression was skipped. If the host declares tools, its "
        "event format may not match the hook. Passing through "
        "unchanged (warned once per session)."
    )


def notice_output(message: str) -> dict:
    return {"systemMessage": message}
