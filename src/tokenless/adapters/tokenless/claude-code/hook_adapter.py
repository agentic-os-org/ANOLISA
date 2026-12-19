"""claude-code hook protocol: host inputs, capabilities and output envelopes."""

from __future__ import annotations

import os
import subprocess

from hook_utils import (
    SHELL_TOOLS,
    is_skill_file,
    is_tokenless_retrieve_command,
    parse_version,
    resolve_binary,
    secure_write_text,
    skip,
    tokenless_retrieve_command_available,
    warn,
)
from result_utils import (
    ToolResult,
    content_origin,
    process_result,
    result_status,
    select_text_field,
)

_CLAUDE_MIN_REPLACE_VERSION = (2, 1, 121)
_CLAUDE_VERSION_CACHE = os.path.join(
    os.path.expanduser("~"), ".tokenless", ".claude-version"
)


def _read_cached_claude_version(cache_key: str) -> tuple | None:
    """The cached probe answer for ``cache_key``, or ``None`` on a miss.

    Only a whole, well-formed record counts as an answer; anything else is a
    miss that falls through to the bounded live probe. An interrupted write
    leaves the key with no version after it, and trusting that — or trusting a
    damaged version line — would pin a wrong verdict for the lifetime of the
    binary, so every later tool call would lose replacement until the CLI
    changed or the cache was removed by hand.

    Decoding is strict on purpose: ``errors="replace"`` would keep the intact
    prefix of a corrupt payload parseable, and a prefix such as ``2.1.12`` is
    worse than no answer at all, because it looks like one — it sits below the
    replacement threshold and never triggers the re-probe that would correct
    it. The parse stays guarded even though ``parse_version`` bounds its own
    integer conversion: this adapter and ``hook_utils`` are installed as
    separate files, so a stale helper must not be able to raise out of the
    hook either.

    Reading bytes also gives up the newline translation the text-mode read used
    to do for free, so it is redone here: the cache sits in a shared HOME and a
    record rewritten with CRLF line endings is still the same record. Left
    alone, the key keeps a trailing carriage return and a perfectly valid
    cache misses forever — the same permanent loss of replacement, only
    reached from the other direction. Translating after the decode keeps that
    fix from costing anything: a payload that is not strict UTF-8 is still a
    miss, never an answer.
    """
    try:
        with open(_CLAUDE_VERSION_CACHE, "rb") as f:
            record = f.read().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    record = record.replace("\r\n", "\n").replace("\r", "\n")
    key, _, ver_str = record.strip().partition("\n")
    if key != cache_key:
        return None
    try:
        return parse_version(ver_str)
    except (TypeError, ValueError):
        return None


def _cached_claude_version(claude_bin: str) -> tuple | None:
    """Return the Claude Code version tuple, caching `claude --version`.

    Any cache miss falls through to the bounded live probe below, and a probe
    that parses rebuilds the cache — so a corrupt cache costs one extra probe
    instead of disabling compression permanently.
    """
    try:
        st = os.stat(claude_bin)
        cache_key = f"{claude_bin}:{int(st.st_mtime)}:{st.st_size}"
    except OSError:
        cache_key = claude_bin

    cached = _read_cached_claude_version(cache_key)
    if cached is not None:
        return cached

    try:
        proc = subprocess.run(
            [claude_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as e:
        warn(f"claude --version failed: {e}")
        return None
    if proc.returncode != 0:
        return None
    ver = parse_version(proc.stdout)
    if ver:
        try:
            # Same hardened write as other ~/.tokenless state files (0o600,
            # symlink-safe) so the cache stays private on shared HOMEs.
            secure_write_text(
                _CLAUDE_VERSION_CACHE, f"{cache_key}\n{proc.stdout.strip()}"
            )
        except OSError:
            pass
    return ver


def _claude_supports_replacement() -> bool:
    """Whether the running Claude Code supports updatedToolOutput (>= 2.1.121).

    Returns False when the version cannot be determined; the hook then
    declares no replacement capability, so unknown versions never receive a
    duplicate compressed payload through additionalContext.
    """
    claude_bin = resolve_binary("claude")
    if not claude_bin:
        return False
    ver = _cached_claude_version(claude_bin)
    return ver is not None and ver >= _CLAUDE_MIN_REPLACE_VERSION


recovery_available = tokenless_retrieve_command_available
is_retrieve_result = is_tokenless_retrieve_command
schema_input = None  # This host has no BeforeModel schema replacement contract.


def post_tool_replacement_capability() -> str:
    if not _claude_supports_replacement():
        return "none"
    return "full_retrievable" if recovery_available() else "lossless_only"


def prepare_input(data: dict) -> dict:
    return data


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
    return {
        "suppressOutput": True,
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": message,
        },
    }


def _grep_content_query(arguments: dict, envelope: dict) -> bool:
    """Keep the default query route. Only unwrap verified context envelopes."""
    context = [arguments.get(key, 0) for key in ("-A", "-B", "-C", "context")]
    if not any(context):
        return True
    if arguments.get("output_mode") != "content" or arguments.get("-n", True) is not True:
        return False
    # bool is a subclass of int, but it is not a valid count.
    if not all(type(value) is int and value >= 0 for value in context):
        return False
    counts = [envelope.get("numLines"), envelope.get("numFiles")]
    counts.extend(
        envelope[key]
        for key in ("totalLines", "appliedLimit", "appliedOffset")
        if key in envelope
    )
    filenames = envelope.get("filenames")
    valid = (
        all(type(value) is int and value >= 0 for value in counts)
        and isinstance(filenames, list)
        and all(isinstance(name, str) for name in filenames)
    )
    if not valid:
        warn("Grep context metadata is missing or invalid. Keeping the original result.")
    return valid


def response(data: dict) -> ToolResult:
    tool = data.get("tool_name", "unknown")
    raw = data.get("tool_response", "")
    value = raw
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
            and envelope["stdout"]
            and envelope.get("stderr") == ""
        ):
            # A Bash envelope with an empty `stderr` has `stdout` as its only
            # stream, for a failed command as for a successful one, so that
            # slot is selected at any length. An empty `stdout` holds nothing
            # to select and keeps the envelope route.
            field = ("stdout", envelope["stdout"])
        elif (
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
    if (
        tool == "Grep"
        and isinstance(value, dict)
        and value.get("mode") == "content"
        and isinstance(value.get("content"), str)
        and isinstance(arguments, dict)
        and _grep_content_query(arguments, value)
    ):
        field = ("content", value["content"])
        origin = "api_response"
    can_replace = _claude_supports_replacement()
    if not can_replace:
        warn(
            "Claude Code < 2.1.121 (or version unknown): "
            "updatedToolOutput unsupported, response compression disabled."
        )
    command = (
        arguments.get("command")
        if origin == "command_output" and isinstance(arguments, dict)
        else None
    )
    status = result_status(
        data.get("status", ""),
        data.get("is_error") is True
        or (isinstance(raw, dict) and raw.get("isError") is True),
        process_result(value) if tool in SHELL_TOOLS else None,
    )
    if (
        can_replace
        and status == "success"
        and isinstance(tool, str)
        and tool.startswith("mcp__")
        and tool.endswith("__browser_snapshot")
        and isinstance(raw, list)
        and len(raw) == 1
        and isinstance(raw[0], dict)
        and raw[0].get("type") == "text"
        and isinstance(raw[0].get("text"), str)
    ):
        # Let Core classify the snapshot text while retaining the host block.
        envelope = raw[0]
        field = ("text", envelope["text"])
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
    updated = result.replacement(output)
    if updated is None:
        warn("tokenless compress returned non-JSON for a structured slot.")
        return diagnostic_output(message)
    if result.field is not None and isinstance(result.value, list):
        updated = [updated]
    specific = {"hookEventName": "PostToolUse", "updatedToolOutput": updated}
    if message:
        specific["additionalContext"] = message
    return {"suppressOutput": True, "hookSpecificOutput": specific}
