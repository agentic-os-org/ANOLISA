"""cosh-ng hook protocol: host inputs, capabilities and output envelopes."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable

from hook_utils import (
    SHELL_TOOLS,
    is_skill_file,
    is_tokenless_retrieve_command,
    parse_version,
    skip,
    tokenless_retrieve_command_available,
    try_parse_json,
    warn,
)
from result_utils import (
    ToolResult,
    content_origin,
    process_result,
    result_status,
    select_text_field,
)


def detect_cosh_ng_runtime() -> tuple | None:
    """Detect if we are running under Cosh-NG and return its version.

    Returns:
        A (major, minor, patch) version tuple if Cosh-NG is detected,
        or (0, 0, 0) if Cosh-NG is detected but version is unknown
        (unsupported), or None if not running under Cosh-NG.

    Detection checks (in order):
      1. ``COSH_NG_VERSION`` environment variable — set by Cosh-NG when
         launching hook processes.
      2. ``COSH_RUNTIME`` environment variable set to ``cosh-ng``.

    The ``(0, 0, 0)`` sentinel means "Cosh-NG detected but version unknown" —
    callers should treat this as "unsupported version" and fail open (disable
    compression) rather than falling back to duplicate injection.
    """
    version_str = os.environ.get("COSH_NG_VERSION", "")
    if version_str:
        ver = parse_version(version_str)
        if ver:
            return ver
        # Detected Cosh-NG but can't parse version — unsupported
        return (0, 0, 0)

    runtime = os.environ.get("COSH_RUNTIME", "")
    if runtime == "cosh-ng":
        # Cosh-NG detected via runtime env var but no version available
        return (0, 0, 0)

    return None


recovery_available = tokenless_retrieve_command_available
is_retrieve_result = is_tokenless_retrieve_command


def post_tool_replacement_capability() -> str:
    if detect_cosh_ng_runtime() in (None, (0, 0, 0)):
        return "none"
    return "full_retrievable" if recovery_available() else "lossless_only"


def prepare_input(data: dict) -> dict:
    return data


def tool_call_id(data: dict) -> str:
    return data.get("tool_use_id") or data.get("toolCallId", "")


def pre_tool_input(data: dict) -> tuple[str, dict | None]:
    return data.get("tool_name", ""), None


# The framing below is read from cosh-core at agentic-os-org/ANOLISA 460dd464:
# ``format_shell_output`` (the ``shell`` tool) and ``format_public_command_output``
# (``run_command``) in ``src/cosh-ng/crates/cosh-core/src/tool/shell.rs``, the
# ``[exit code: N]`` line ``CoshCore`` appends to a truncated ``run_command``
# result in ``src/cosh-ng/crates/cosh-core/src/core.rs``, and the notice
# ``OutputTruncator::truncate`` appends in
# ``src/cosh-ng/crates/cosh-core/src/truncator.rs`` when a tool result exceeds
# the host's context budget.
_TRAILING_EXIT_CODE_RE = re.compile(
    r"\n\[exit code: (-?\d+)\](?:\n"
    r"\[Retained output result_id: [^\n]*\](?:\n"
    r"\[Retained output contains redacted text\])?"
    r"|\n\[Command output not retained: [^\n]*\])?\n?$"
)
_ENGINE_TRUNCATION_RE = re.compile(
    r"\n\n\[output truncated: \d+ bytes / \d+ lines → \d+ bytes\]$"
)
_STDERR_SECTION_SEP = "\n[stderr]\n"
_STDERR_SECTION_HEAD = "[stderr]\n"
# Status lines ``format_public_command_output`` prepends when the capture is
# incomplete. They say why the output is incomplete and must never be
# compressed.
_PUBLIC_BANNERS = (
    re.compile(r"command output exceeded the \d+ MiB pipe limit; [^\n]*\n"),
    re.compile(r"command output drain timed out; [^\n]*\n"),
)
_SHELL_DRAIN_BANNER = "[command output drain timed out; showing the collected head]\n"
_SHELL_TRUNCATION_BANNER_RE = re.compile(
    r"\[shell (?:stdout and stderr|stdout|stderr) exceeded the \d+-byte limit;"
    r" [^\n]*\]\n\n"
)
_SHELL_EXIT_CODE_LINE_RE = re.compile(r"\[exit code: (-?\d+)\]\n")


def _failed_shell_status(data: dict, tool_name: str) -> int | None:
    """Return the status ``shell`` prints ahead of a failed command's output.

    ``is_error`` alone does not mean that the command failed: a redacted
    credential sets it too, with ``exit_code`` 0. A command ended by a signal
    has no ``exit_code``, and the host prints -1.
    """
    if tool_name != "shell" or data.get("is_error") is not True:
        return None
    code = data.get("exit_code")
    if code is None:
        return -1
    return code if type(code) is int and code != 0 else None


def _peel_status_header(
    text: str, failed_status: int | None
) -> tuple[str, str, int | None]:
    """Split the status lines ``format_shell_output`` prepends to the output.

    The exit-status line follows a banner, or stands alone when the ``shell``
    command failed with ``failed_status``. Any other line of that form is
    command output.

    Returns the header, the remaining body and the exit status the host
    printed in it, or ``None`` when it printed none.
    """
    header = ""
    body = text
    exit_code = None
    if body.startswith(_SHELL_DRAIN_BANNER):
        header += _SHELL_DRAIN_BANNER
        body = body[len(_SHELL_DRAIN_BANNER) :]
    truncated = _SHELL_TRUNCATION_BANNER_RE.match(body)
    if truncated is not None:
        header += truncated.group()
        body = body[truncated.end() :]
    exit_line = _SHELL_EXIT_CODE_LINE_RE.match(body)
    if exit_line is not None and (header or exit_line.group(1) == str(failed_status)):
        header += exit_line.group()
        body = body[exit_line.end() :]
        exit_code = int(exit_line.group(1))
    return header, body, exit_code


def _unwrap_cosh_shell_text(
    text: str,
    tool_name: str,
    failed_status: int | None,
) -> tuple[str, Callable[[str], str], int | None] | None:
    """Unwrap Cosh-NG shell framing around the primary stream.

    Returns ``(primary, recompose, exit_code)`` or ``None`` when *text* has no
    shell framing or nothing is left to compress. The framing is kept out of
    the stream and restored verbatim by ``recompose``:

    - the status lines ``format_public_command_output`` (``run_command``) and
      ``format_shell_output`` (``shell``) prepend for an incomplete capture,
      and the ``[exit code: N]\\n`` line that starts a failed ``shell`` result;
    - the ``[stderr]`` section, which opens at the last ``\\n[stderr]\\n``
      marker and may start a stderr-only ``shell`` body as ``[stderr]\\n``;
    - the ``\\n[exit code: N]\\n`` that ends ``run_command`` output,
      including the retained or not-retained line the host appends after an
      engine-truncated result;
    - the ``[output truncated: ...]`` notice the host appends when a result
      exceeds its context budget, with the exit-status line it adds behind
      that notice when the cut result is retained.

    ``exit_code`` is the status the host printed in one of its exit-status
    lines, or ``None`` when it printed none. The ``shell`` tool prints one for
    an incomplete capture and, depending on the Cosh-NG version, for every
    failed command that printed output. ``failed_status`` is the status such a
    line has to show, or ``None`` when the command did not fail.

    Stdout that prints a ``[stderr]`` marker line itself is split at the last
    one: the primary stream ends early and the rest is kept verbatim in the
    stderr position, so the text stays intact and only the compression
    opportunity shrinks.
    """
    prefix = ""
    body = text
    for banner in _PUBLIC_BANNERS:
        matched = banner.match(body)
        if matched is not None:
            prefix += matched.group()
            body = body[matched.end() :]
    header, body, exit_code = _peel_status_header(body, failed_status)
    prefix += header
    suffix = ""
    exit_match = (
        _TRAILING_EXIT_CODE_RE.search(body) if tool_name == "run_command" else None
    )
    if exit_match is not None:
        suffix = body[exit_match.start() :]
        body = body[: exit_match.start()]
        exit_code = int(exit_match.group(1))
    truncated = _ENGINE_TRUNCATION_RE.search(body)
    if truncated is not None:
        suffix = body[truncated.start() :] + suffix
        body = body[: truncated.start()]

    if _STDERR_SECTION_SEP in body:
        stdout_part, stderr_part = body.rsplit(_STDERR_SECTION_SEP, 1)
        if stdout_part:
            # Compress stderr when stdout is below the 200-character text
            # compression floor and stderr can benefit. A short stdout must
            # not hide a long stderr log from Core; the other stream and its
            # section marker are restored verbatim.
            if len(stdout_part) < 200 <= len(stderr_part):
                return (
                    stderr_part,
                    lambda compressed: (
                        f"{prefix}{stdout_part}{_STDERR_SECTION_SEP}"
                        f"{compressed}{suffix}"
                    ),
                    exit_code,
                )
            return (
                stdout_part,
                lambda compressed: (
                    f"{prefix}{compressed}{_STDERR_SECTION_SEP}{stderr_part}{suffix}"
                ),
                exit_code,
            )
        if stderr_part:
            return (
                stderr_part,
                lambda compressed: f"{prefix}{_STDERR_SECTION_SEP}{compressed}{suffix}",
                exit_code,
            )
    elif body.startswith(_STDERR_SECTION_HEAD) and body != _STDERR_SECTION_HEAD:
        stderr_part = body[len(_STDERR_SECTION_HEAD) :]
        return (
            stderr_part,
            lambda compressed: f"{prefix}{_STDERR_SECTION_HEAD}{compressed}{suffix}",
            exit_code,
        )
    if body and (prefix or suffix):
        return body, lambda compressed: f"{prefix}{compressed}{suffix}", exit_code
    return None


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
    if detect_cosh_ng_runtime() in (None, (0, 0, 0)):
        warn("Unsupported Cosh-NG version. Response compression disabled (fail open).")
        skip()
    tool = data.get("tool_name", "unknown")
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
    original_value = value
    recompose = None
    exit_code = None
    if tool in SHELL_TOOLS and isinstance(value, str):
        framed = _unwrap_cosh_shell_text(value, tool, _failed_shell_status(data, tool))
        if framed is not None:
            value, recompose, exit_code = framed
    envelope = value
    if tool in SHELL_TOOLS and isinstance(value, str) and recompose is None:
        parsed = try_parse_json(value)
        if isinstance(parsed, dict):
            envelope = parsed
    # Keep the legacy structured result route; current llmContent is text.
    minimum = 2000 if isinstance(value, dict) else 200
    field = None
    if tool in SHELL_TOOLS and recompose is None:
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
    can_replace = True
    command = (
        arguments.get("command")
        if origin == "command_output" and isinstance(arguments, dict)
        else None
    )
    status = result_status(
        data.get("status", ""),
        data.get("is_error") is True
        or (wrapper is not None and wrapper.get("isError") is True),
        process_result(original_value) if tool in SHELL_TOOLS else None,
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
        exit_code=exit_code,
        # The peeled stream is whatever the command printed. It may parse as
        # JSON, including JSON with shell-shaped keys, and is never a host
        # envelope.
        text_slot=recompose is not None,
        recompose=recompose,
    )


def response_output(data: dict, result: ToolResult, output: str, message: str) -> dict:
    updated = (
        result.recompose(output)
        if result.recompose is not None
        else result.replacement(output)
    )
    # The host only consumes string replacements, including shell JSON.
    if not isinstance(updated, str):
        updated = json.dumps(updated, separators=(",", ":"), ensure_ascii=False)
    specific = {"hookEventName": "PostToolUse", "updatedToolResponse": updated}
    if message:
        specific["additionalContext"] = message
    return {"suppressOutput": True, "hookSpecificOutput": specific}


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
