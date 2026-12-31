"""qoder hook protocol: host inputs, capabilities and output envelopes."""

from __future__ import annotations

import json

from hook_utils import (
    SHELL_TOOLS,
    is_skill_file,
    is_tokenless_retrieve_command,
    skip,
    tokenless_retrieve_command_available,
    warn,
)
from result_utils import (
    ToolResult,
    content_origin,
    extract_exit_code,
    process_result,
    result_status,
    select_text_field,
)

recovery_available = tokenless_retrieve_command_available
is_retrieve_result = is_tokenless_retrieve_command
schema_input = None  # This host has no BeforeModel schema replacement contract.

_MULTIMODAL_BLOCK_TYPES = frozenset(
    {"image", "audio", "resource", "resource_link", "embedded_resource"}
)
_MULTIMODAL_PAYLOAD_KEYS = (
    "data",
    "mimeType",
    "resource",
    "uri",
    "blob",
    "source",
    "url",
)
_MCP_LAZY_TOOLS = frozenset({"mcp_list", "mcp_get", "mcp_call"})


def _is_mcp_telemetry(value: object) -> bool:
    return (
        isinstance(value, dict)
        and {"mcp_operation", "mcp_invocation_path"} <= value.keys()
    )


def _is_text_block(item: object) -> bool:
    return (
        isinstance(item, dict)
        and item.get("type") == "text"
        and isinstance(item.get("text"), str)
    )


def _is_multimodal_block(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    block_type = item.get("type")
    return (
        isinstance(block_type, str)
        and block_type in _MULTIMODAL_BLOCK_TYPES
        and any(key in item for key in _MULTIMODAL_PAYLOAD_KEYS)
    )


def _contains_multimodal_blocks(value: object) -> bool:
    if isinstance(value, list):
        return any(_is_multimodal_block(item) for item in value)
    if isinstance(value, dict) and isinstance(value.get("content"), list):
        return any(_is_multimodal_block(item) for item in value["content"])
    return False


def _is_content_block_list(value: object) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(_is_text_block(item) or _is_multimodal_block(item) for item in value)
    )


def _normalize_content_blocks(value: object) -> list[dict] | None:
    """Wrap bare omission-notice strings into text blocks Qoder retains."""
    if not isinstance(value, list):
        return None
    normalized: list[dict] = []
    for item in value:
        if isinstance(item, str):
            text = item
            # Qoder renders returnDisplay by concatenating text blocks with "".
            if (
                text
                and not text.startswith("\n")
                and normalized
                and normalized[-1]["text"]
                and not normalized[-1]["text"].endswith("\n")
            ):
                text = "\n" + text
            normalized.append({"type": "text", "text": text})
        elif _is_text_block(item):
            normalized.append(item)
        else:
            return None
    return normalized


def _is_cjk(codepoint: int) -> bool:
    return (
        0x4E00 <= codepoint <= 0x9FFF
        or 0x3400 <= codepoint <= 0x4DBF
        or 0xF900 <= codepoint <= 0xFAFF
        or 0x20000 <= codepoint <= 0x2A6DF
        or 0x2A700 <= codepoint <= 0x2B73F
        or 0x2B740 <= codepoint <= 0x2B81F
        or 0x2B820 <= codepoint <= 0x2CEAF
        or 0x2CEB0 <= codepoint <= 0x2EBEF
        or 0x30000 <= codepoint <= 0x3134F
        or 0x3100 <= codepoint <= 0x312F
        or 0xAC00 <= codepoint <= 0xD7AF
        or 0x3040 <= codepoint <= 0x309F
        or 0x30A0 <= codepoint <= 0x30FF
    )


def _estimate_tokens(text: str) -> int:
    """Mirror tokenless_protocol::estimate_tokens (heuristic-v1)."""
    cjk = sum(1 for ch in text if _is_cjk(ord(ch)))
    return cjk + (len(text) - cjk + 3) // 4


def _has_net_benefit(original: str, delivered: str, message: str) -> bool:
    extra_chars = len(message) if message else 0
    extra_tokens = _estimate_tokens(message) if message else 0
    return (
        len(delivered) + extra_chars < len(original)
        and _estimate_tokens(delivered) + extra_tokens < _estimate_tokens(original)
    )


def _has_shell_envelope_blockers(envelope: dict) -> bool:
    """Return True when a Qoder shell envelope carries state replacement would lose."""
    if envelope.get("kind") not in (None, "completed"):
        return True
    for flag in ("interrupted", "timedOut", "isError", "isImage"):
        if envelope.get(flag) not in (None, False):
            return True
    if envelope.get("signal") is not None or envelope.get("error") is not None:
        return True
    for key in (
        "persistedOutput",
        "persistedOutputPath",
        "persistedOutputSize",
        "backgroundTaskId",
    ):
        if envelope.get(key) is not None:
            return True
    for aux in ("staleReadFileStateHint", "errorMessage"):
        val = envelope.get(aux)
        if val is not None and val != "":
            return True
    return _contains_multimodal_blocks(envelope)


def _bash_stdout_slot(envelope: dict) -> tuple[str, str] | None:
    """Select Bash stdout only when Qoder's object replacement drops no fields.

    Qoder's PostToolUse handler extracts only ``stdout`` from a dict
    ``updatedToolOutput`` (dropping ``stderr``, ``returnCodeInterpretation``,
    ``staleReadFileStateHint``, ``persistedOutput*``, ``backgroundTaskId``,
    ``errorMessage``, and multimodal blocks), while CodeMode requires
    ``toolUseResult`` to remain a completed object. Pass through whenever any
    auxiliary field or non-completed state is present.
    """
    stdout = envelope.get("stdout")
    if not isinstance(stdout, str):
        return None
    stderr = envelope.get("stderr")
    if stderr is not None and stderr != "":
        return None
    interpretation = envelope.get("returnCodeInterpretation")
    if interpretation is not None and interpretation != "":
        return None
    if _has_shell_envelope_blockers(envelope):
        return None
    return ("stdout", stdout)


def _has_powershell_exit_blocker(envelope: dict, data: dict) -> bool:
    """Block PowerShell replacement on nonzero or non-integer exit codes.

    Checks the same exit-code sources as ``result_utils.extract_exit_code``
    (envelope, nested ``process``, and top-level hook payload) so replacement
    eligibility stays aligned with PostTool request construction.
    """
    if extract_exit_code(envelope, data) not in (None, 0):
        return True
    for source in (envelope, envelope.get("process"), data):
        if not isinstance(source, dict):
            continue
        for key in ("exit_code", "exitCode", "returncode", "return_code"):
            value = source.get(key)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value != 0
            ):
                return True
    return False


def _powershell_slot(
    envelope: dict, minimum: int, data: dict
) -> tuple[str, str] | None:
    """Select the dominant PowerShell stream when plain-text rendering is faithful."""
    if _has_shell_envelope_blockers(envelope):
        return None
    if _has_powershell_exit_blocker(envelope, data):
        return None
    for stream in ("stdout", "stderr"):
        val = envelope.get(stream)
        if val is not None and not isinstance(val, str):
            return None
    interpretation = envelope.get("returnCodeInterpretation")
    if interpretation is not None and not isinstance(interpretation, str):
        return None
    return select_text_field(envelope, ("stdout", "stderr"), minimum)


def _format_powershell_text(envelope: dict, field_name: str, body: str) -> str:
    """Match Qoder PowerShellTool's plain-text llmContent framing."""
    stdout = body if field_name == "stdout" else (envelope.get("stdout") or "")
    stderr = body if field_name == "stderr" else (envelope.get("stderr") or "")
    parts = [f"stdout:\n{stdout or '(empty)'}", f"stderr:\n{stderr or '(empty)'}"]
    interpretation = envelope.get("returnCodeInterpretation")
    if isinstance(interpretation, str) and interpretation:
        parts.append(interpretation)
    return "\n".join(parts)


def post_tool_replacement_capability() -> str:
    return "full_retrievable" if recovery_available() else "lossless_only"


def _namespace_mcp_tool(tool: str, server: object) -> str:
    """Keep lazy MCP tool names outside native SKIP_TOOLS / SHELL_TOOLS namespaces."""
    if tool.startswith("mcp__"):
        return tool
    if isinstance(server, str) and server:
        return f"mcp__{server}__{tool}"
    return f"mcp__{tool}"


def prepare_input(data: dict) -> dict:
    if data.get("tool_name") != "mcp_call" or _is_mcp_telemetry(
        data.get("tool_response")
    ):
        return data
    resolved = None
    mcp_ctx = data.get("mcp_context")
    if isinstance(mcp_ctx, dict):
        tool = mcp_ctx.get("tool_name")
        if isinstance(tool, str) and tool:
            resolved = _namespace_mcp_tool(tool, mcp_ctx.get("server_name"))
    if resolved is None:
        tool_input = data.get("tool_input")
        if isinstance(tool_input, dict):
            target = tool_input.get("toolName")
            if isinstance(target, str) and target:
                server = tool_input.get("serverName") or tool_input.get("server_name")
                resolved = _namespace_mcp_tool(target, server)
    return {**data, "tool_name": resolved} if resolved else data


def tool_call_id(data: dict) -> str:
    return data.get("tool_use_id") or data.get("toolCallId", "")


def pre_tool_input(data: dict) -> tuple[str, dict | None]:
    return data.get("tool_name", ""), None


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
    # Omit suppressOutput: qodercli replaces returnDisplay with a placeholder when true.
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": message,
        },
    }


def response(data: dict) -> ToolResult:
    tool = data.get("tool_name", "unknown")
    if not isinstance(tool, str):
        tool = "unknown"
    raw = data.get("tool_response", "")
    if tool in _MCP_LAZY_TOOLS and _is_mcp_telemetry(raw):
        # Telemetry-only callbacks carry no tool output to compress.
        skip()
    value = raw
    if isinstance(value, str) and is_skill_file(value):
        skip()
    envelope = value
    minimum = 200
    can_replace = True
    field = None
    status = result_status(
        data.get("status", ""),
        data.get("is_error") is True
        or (isinstance(raw, dict) and raw.get("isError") is True),
        process_result(value) if tool in SHELL_TOOLS else None,
    )
    if tool == "Bash" and isinstance(envelope, dict):
        field = _bash_stdout_slot(envelope)
        can_replace = field is not None
    elif tool == "PowerShell" and isinstance(envelope, dict):
        field = (
            None
            if status != "success"
            else _powershell_slot(envelope, minimum, data)
        )
        can_replace = field is not None
    elif tool in SHELL_TOOLS:
        field = select_text_field(envelope, ("stdout", "stderr"), minimum)
    elif _contains_multimodal_blocks(value):
        can_replace = False
    arguments = data.get("tool_input", {})
    origin = content_origin(tool)
    command = (
        arguments.get("command")
        if origin == "command_output" and isinstance(arguments, dict)
        else None
    )
    return ToolResult(
        value,
        envelope,
        field,
        origin,
        command,
        status,
        can_replace,
        field is not None or not isinstance(raw, (dict, list)),
    )


def response_output(data: dict, result: ToolResult, output: str, message: str) -> dict:
    if not result.replace_output:
        warn("tokenless compress returned an applied result for non-replaceable Qoder output.")
        return diagnostic_output(message)
    tool = data.get("tool_name")
    if (
        tool == "PowerShell"
        and result.field is not None
        and isinstance(result.envelope, dict)
    ):
        original_text = _format_powershell_text(
            result.envelope, result.field[0], result.field[1]
        )
        updated_text = _format_powershell_text(result.envelope, result.field[0], output)
        if not _has_net_benefit(original_text, updated_text, message):
            return diagnostic_output(message)
        updated: object = updated_text
    else:
        updated = result.replacement(output)
        if updated is None:
            warn("tokenless compress returned non-JSON for a structured slot.")
            return diagnostic_output(message)
        if result.field is None and _is_content_block_list(result.value):
            wrapped = isinstance(updated, list) and any(
                isinstance(i, str) for i in updated
            )
            normalized = _normalize_content_blocks(updated)
            if normalized is None:
                return diagnostic_output(message)
            serialized = json.dumps(
                normalized, separators=(",", ":"), ensure_ascii=False
            )
            if not _has_net_benefit(result.content(), serialized, message):
                return diagnostic_output(message)
            if wrapped and not _has_net_benefit(
                "".join(block["text"] for block in result.value),
                "".join(block["text"] for block in normalized),
                message,
            ):
                return diagnostic_output(message)
            # Return a raw list so qodercli keeps text blocks instead of escaping JSON.
            updated = normalized
        elif (
            result.field is None
            and isinstance(result.value, dict)
            and _is_content_block_list(result.value.get("content"))
        ):
            if not isinstance(updated, dict):
                return diagnostic_output(message)
            raw_blocks = updated.get("content")
            wrapped = isinstance(raw_blocks, list) and any(
                isinstance(i, str) for i in raw_blocks
            )
            normalized = _normalize_content_blocks(raw_blocks)
            if normalized is None:
                return diagnostic_output(message)
            candidate = {**updated, "content": normalized}
            serialized = json.dumps(
                candidate, separators=(",", ":"), ensure_ascii=False
            )
            if not _has_net_benefit(result.content(), serialized, message):
                return diagnostic_output(message)
            if wrapped and not _has_net_benefit(
                "".join(block["text"] for block in result.value["content"]),
                "".join(block["text"] for block in normalized),
                message,
            ):
                return diagnostic_output(message)
            updated = serialized
        elif not isinstance(updated, str) and not (
            tool == "Bash"
            and result.field is not None
            and result.field[0] == "stdout"
        ):
            # Native Bash keeps its object when clean; other shapes need text.
            updated = (
                json.dumps(updated, separators=(",", ":"), ensure_ascii=False)
                if result.field is not None
                else output
            )
    specific = {"hookEventName": "PostToolUse", "updatedToolOutput": updated}
    if message:
        specific["additionalContext"] = message
    return {"hookSpecificOutput": specific}
