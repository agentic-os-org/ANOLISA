"""qwenwork hook protocol: host inputs, capabilities and output envelopes."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "hooks", "shared"))

import hook_utils
from hook_utils import (
    SHELL_TOOLS,
    _bare_retrieve_hash,
    is_skill_file,
    is_tokenless_retrieve_command,
    resolve_data_directory,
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

AGENT_ID = "qwenwork"
schema_input = None  # This host has no BeforeModel schema replacement contract.

_QWENWORK_WORKSPACE_SHELLS = frozenset(
    {
        "mcp__workspace__bash",
        "mcp__qw-builtin__mcp_workspace_bash",
        "mcp__qw-builtin__mcp__workspace__bash",
    }
)
# Observed QwenWorkCN 2.3.4 / 2.5.2 macOS desktop Bash preview defaults
# (16 KiB UTF-8 in some modes; default 2,000-line cap). A lower host-configured
# line limit is not visible in the PostToolUse payload.
_NATIVE_BASH_PREVIEW_BYTES = 16 * 1024
_NATIVE_BASH_PREVIEW_LINES = 2000
_EXIT_CODE_KEYS = ("exit_code", "exitCode", "returncode", "return_code")
_MULTIMODAL_BLOCK_TYPES = frozenset(
    {"image", "audio", "resource", "resource_link", "embedded_resource"}
)
_QWENWORK_RECOVERY: dict[str, str] | None = None
_QWENWORK_SHELL_RECOVERY = False


def _is_rewrite_hook(token: str) -> bool:
    """Whether a registered PreToolUse command token invokes this plugin's
    rewrite hook. The Windows installer rewrites the command into the
    PowerShell form `& '<python>' -X utf8 -B
    "${env:QODER_PLUGIN_ROOT}/hooks/shared/rewrite_hook.py"`, whose token
    split never yields a bare `rewrite_hook.py`, so also accept the
    plugin's own `hooks/shared/` path form; arbitrary external paths do
    not count.
    """
    if os.path.basename(token) != "rewrite_hook.py":
        return False
    return token == "rewrite_hook.py" or token.replace("\\", "/").endswith(
        "hooks/shared/rewrite_hook.py"
    )


def _prepare_qwenwork_recovery(
    plugin_root: str, payload: dict
) -> dict[str, str] | None:
    if not os.path.isabs(plugin_root):
        return None
    root = Path(plugin_root)
    binary = root / "bin/tokenless.exe" if os.name == "nt" else root / "bin/tokenless"
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return None
    # run-hook.sh is the POSIX launcher; the Windows installer rewrites the
    # registered hook commands to invoke Python directly under PowerShell,
    # so only the shared rewrite script is required on both platforms.
    required = [root / "hooks/shared/rewrite_hook.py"]
    if os.name != "nt":
        required.append(root / "hooks/run-hook.sh")
    if not all(path.is_file() and os.access(path, os.R_OK) for path in required):
        return None
    session_id = payload.get("session_id")
    call_id = tool_call_id(payload)
    if not isinstance(session_id, str) or not session_id or not call_id:
        return None
    try:
        data_dir = resolve_data_directory()
        hooks = json.loads((root / "hooks/hooks.json").read_text())["hooks"][
            "PreToolUse"
        ]
        covered = set()
        for group in hooks:
            if any(
                hook.get("type") == "command"
                and any(
                    _is_rewrite_hook(token)
                    for token in shlex.split(hook.get("command", ""))
                )
                for hook in group.get("hooks", [])
            ):
                covered.update(
                    tool
                    for tool in {"Bash", "PowerShell", *_QWENWORK_WORKSPACE_SHELLS}
                    if re.fullmatch(group.get("matcher", ".*"), tool)
                )
        # `Bash` is the required anchor: every host emits it (the POSIX
        # source matcher covers only Bash and the workspace shells). On
        # Windows the installer additionally appends `|PowerShell` because
        # Windows hosts may deliver shell tool events as PowerShell; a
        # registered matcher without that coverage cannot receive every
        # shell event, so the bridge stays unavailable and only lossless
        # candidates apply.
        required = {"Bash", *_QWENWORK_WORKSPACE_SHELLS}
        if os.name == "nt":
            required.add("PowerShell")
        if not required <= covered:
            return None
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
        AttributeError,
        re.error,
    ):
        return None
    return {
        "binary": str(binary),
        "TOKENLESS_AGENT_ID": "qwenwork",
        "TOKENLESS_SESSION_ID": session_id,
        "TOKENLESS_TOOL_USE_ID": call_id,
        "TOKENLESS_DATA_DIR": data_dir,
        # Empty values also override any different defaults in the model shell.
        "TOKENLESS_STASH_DB": os.environ.get("TOKENLESS_STASH_DB", ""),
        "DSH_TOKENLESS_STASH_DB": os.environ.get("DSH_TOKENLESS_STASH_DB", ""),
    }


_QWENWORK_RETRIEVE_ENV = (
    "TOKENLESS_AGENT_ID",
    "TOKENLESS_SESSION_ID",
    "TOKENLESS_TOOL_USE_ID",
    "TOKENLESS_DATA_DIR",
    "TOKENLESS_STASH_DB",
    "DSH_TOKENLESS_STASH_DB",
)


def _powershell_quote(value: str) -> str:
    """Single-quote a value for PowerShell.

    PowerShell treats the smart quotation marks ‘ ’ “ ” as ordinary string
    delimiters (about_Quoting_Rules), so each of them — like the ASCII
    apostrophe — must be doubled inside a single-quoted string. Doubling is
    the only escape form inside single quotes; anything else would corrupt
    Stash paths passed verbatim.
    """
    delimiters = ("'", "‘", "’", "“", "”")
    return "'" + "".join(
        character + character if character in delimiters else character
        for character in value
    ) + "'"


_MANAGED_TOOL_HOOKS = "managed-tool-hooks-v1"


def _is_powershell_event(tool_name: str) -> bool:
    """Whether this host event runs its shell commands in PowerShell.

    The same signal the RTK rewrite uses (the Core rewrites
    ``tool_name == "PowerShell"`` events into the anchored PowerShell form):
    either the event is already a PowerShell tool, or the manifest-declared
    managed engine compatibility flag renames the host's ``Bash`` event to
    PowerShell before the rewrite dispatch. Non-string tool names fail open
    (this hook must never crash the host's PreToolUse).
    """
    return (
        isinstance(tool_name, str)
        and (
            tool_name.lower() == "powershell"
            or (
                tool_name == "Bash"
                and os.name == "nt"
                and os.environ.get("QWENWORK_PLUGIN_HOOK_COMPATIBILITY")
                == _MANAGED_TOOL_HOOKS
            )
        )
    )


def _qwenwork_retrieve_command(key: str, tool_name: str) -> str | None:
    # The key is interpolated verbatim into the emitted command; accept only
    # the 24-hex form the Marker grammar allows (both engines share this
    # single rewrite exit).
    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{24}", key):
        return None
    if _QWENWORK_RECOVERY is None:
        return None
    runtime = _QWENWORK_RECOVERY
    if _is_powershell_event(tool_name):
        # Same shape as the Core's anchored PowerShell rewrite
        # (anchor_powershell_rtk): the shell process may outlive one tool
        # call, so the overrides are set inside try and the previous
        # process-scope values are restored in finally, with the exit status
        # carried out of the script block. An empty value still deletes the
        # variable (`$env:NAME = ''`), which is harmless: the CLI filters
        # empty overrides, and the save/restore returns the shell to its
        # previous state either way.
        values = [(name, runtime[name]) for name in _QWENWORK_RETRIEVE_ENV]
        saves = " ".join(
            f"$tokenlessOld{index} = [Environment]::GetEnvironmentVariable('{name}', 'Process');"
            for index, (name, _) in enumerate(values)
        )
        assignments = " ".join(
            f"$env:{name} = {_powershell_quote(value)};" for name, value in values
        )
        restores = " ".join(
            f"[Environment]::SetEnvironmentVariable('{name}', $tokenlessOld{index}, 'Process');"
            for index, (name, _) in enumerate(values)
        )
        return (
            f"& {{ [CmdletBinding()] param(); {saves} try {{ {assignments} "
            f"& {_powershell_quote(runtime['binary'])} retrieve {key}\n"
            f"}} finally {{ $tokenlessOk = $?; $tokenlessExit = $LASTEXITCODE; {restores} "
            "$global:LASTEXITCODE = $tokenlessExit } "
            "if (-not $tokenlessOk) { $ErrorActionPreference = 'Ignore'; "
            "$PSCmdlet.WriteError([System.Management.Automation.ErrorRecord]::new("
            "[Exception]::new('Command failed'), 'TokenlessCommandFailed', "
            "[System.Management.Automation.ErrorCategory]::NotSpecified, $null)) } }"
        )
    arguments = ["/usr/bin/env"]
    for name in _QWENWORK_RETRIEVE_ENV:
        arguments.append(f"{name}={runtime[name]}")
    arguments.extend((runtime["binary"], "retrieve", key))
    return " ".join(shlex.quote(argument) for argument in arguments)


def rewrite_qwenwork_retrieve(tool_name: str, arguments: dict) -> dict | None:
    """Anchor a standalone recovery command to the same private runtime as its Hook."""
    command = arguments.get("command")
    if tool_name not in SHELL_TOOLS or not isinstance(command, str):
        return None
    key = _bare_retrieve_hash(command)
    rewritten = (
        _qwenwork_retrieve_command(key, tool_name) if key is not None else None
    )
    return {**arguments, "command": rewritten} if rewritten is not None else None


def is_retrieve_result(tool_name: str, arguments: object) -> bool:
    """Recognize the exact local recovery command emitted by Tokenless markers."""
    if tool_name not in SHELL_TOOLS or not isinstance(arguments, dict):
        return False
    command = arguments.get("command")
    if not isinstance(command, str):
        return False
    if _bare_retrieve_hash(command) is not None:
        return True
    if _QWENWORK_RECOVERY is None:
        return False
    # The PowerShell form wraps the command in a try/finally script block, so
    # the key is not the last argument; recognize by exact equality against
    # the generated command for each hash present in the script. Exact
    # equality keeps pipelines and user-supplied wrappers unrecognized.
    for candidate in set(re.findall(r"(?<![0-9a-f])[0-9a-f]{24}(?![0-9a-f])", command)):
        if command == _qwenwork_retrieve_command(candidate, tool_name):
            return True
    try:
        arguments = shlex.split(command)
    except ValueError:
        return False
    if not arguments or not re.fullmatch(r"[0-9a-f]{24}", arguments[-1]):
        return False
    # Only our exact command is recovery; pipelines and user-supplied wrappers
    # must not inherit the exemption from response compression.
    return command == _qwenwork_retrieve_command(arguments[-1], tool_name)


def _is_native_bash_preview(tool_name: object, response: object) -> bool:
    if sys.platform != "darwin" or tool_name != "Bash":
        return False
    envelope = process_result(response)
    parts = (
        (envelope.get("stdout"), envelope.get("stderr"))
        if envelope is not None
        else (response,)
    )
    streams = tuple(part for part in parts if isinstance(part, str) and part)
    # The desktop limits the combined output. Avoid encoding large streams
    # just to measure them, and tolerate lone surrogates in JSON input.
    if sum(map(len, streams)) >= _NATIVE_BASH_PREVIEW_BYTES:
        return True
    if sum(len(stream.encode("utf-8", errors="replace")) for stream in streams) >= (
        _NATIVE_BASH_PREVIEW_BYTES
    ):
        return True
    return sum(
        stream.count("\n") + (not stream.endswith("\n")) for stream in streams
    ) >= _NATIVE_BASH_PREVIEW_LINES


def prepare_hook_input(input_data: dict) -> dict:
    """Map QwenWork workspace shell events to the shared Bash contract."""
    global _QWENWORK_RECOVERY, _QWENWORK_SHELL_RECOVERY
    tool_name = input_data.get("tool_name")
    response = input_data.get("tool_response")
    if _is_native_bash_preview(tool_name, response):
        # The desktop hook projection omits Bash truncation metadata.
        # At or past its preview limits, keep the native result and saved-output path.
        skip()
    workspace_shell = (
        isinstance(tool_name, str) and tool_name in _QWENWORK_WORKSPACE_SHELLS
    )
    plugin_root = os.environ.get("QODER_PLUGIN_ROOT", "")
    private_bin = os.path.join(plugin_root, "bin")
    has_private_bin = os.path.isabs(plugin_root) and os.path.isdir(private_bin)
    # Workspace shells and private runtimes need the bridge to reach this Stash.
    _QWENWORK_SHELL_RECOVERY = (
        not (workspace_shell or has_private_bin)
        and tokenless_retrieve_command_available()
    )
    if has_private_bin:
        os.environ["PATH"] = private_bin + os.pathsep + os.environ.get("PATH", "")
        hook_utils._resolved_cache.clear()

    _QWENWORK_RECOVERY = _prepare_qwenwork_recovery(plugin_root, input_data)

    if not workspace_shell:
        return input_data

    cwd = input_data.get("cwd")
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or not os.path.isdir(cwd):
        warn("workspace shell hook has no valid cwd. Passing through unchanged.")
        skip()
    # Let Tokenless resolve its default database directory and carry it into
    # RTK commands. Hook state must not default to the workspace either.
    try:
        data_dir = resolve_data_directory()
    except (OSError, ValueError, RuntimeError) as error:
        warn(f"{error}. Passing through unchanged.")
        skip()
    hook_utils._OPTIMIZATION_STATE_DIR = os.path.join(data_dir, "hook-state")
    normalized = {**input_data, "tool_name": "Bash"}
    if isinstance(response, list):
        if not (
            len(response) == 1
            and isinstance(response[0], dict)
            and set(response[0]) == {"type", "text"}
            and response[0]["type"] == "text"
            and isinstance(response[0]["text"], str)
        ):
            # Preserve multimodal blocks and metadata we cannot round-trip.
            skip()
        normalized["tool_response"] = response[0]["text"]
    return normalized


def recovery_available() -> bool:
    return _QWENWORK_SHELL_RECOVERY or _QWENWORK_RECOVERY is not None


def post_tool_replacement_capability() -> str:
    return "full_retrievable" if recovery_available() else "lossless_only"


def prepare_input(data: dict) -> dict:
    return prepare_hook_input(data)


def tool_call_id(data: dict) -> str:
    return data.get("tool_use_id") or data.get("toolCallId", "")


def recovery_pre_tool_input(data: dict) -> dict | None:
    tool_name = data.get("tool_name", "")
    arguments = data.get("tool_input")
    if not isinstance(tool_name, str):
        return None
    if tool_name in _QWENWORK_WORKSPACE_SHELLS:
        tool_name = "Bash"
    if not is_tokenless_retrieve_command(tool_name, arguments):
        return None

    global _QWENWORK_RECOVERY
    _QWENWORK_RECOVERY = _prepare_qwenwork_recovery(
        os.environ.get("QODER_PLUGIN_ROOT", ""), data
    )
    return rewrite_qwenwork_retrieve(tool_name, arguments)


def pre_tool_input(data: dict) -> tuple[str, dict | None]:
    raw = data.get("tool_name")
    name = raw if isinstance(raw, str) else ""
    recovery_input = rewrite_qwenwork_retrieve(name, data.get("tool_input", {}))
    if _is_powershell_event(name):
        # The manifest-declared managed engine runs its "Bash" events in
        # PowerShell; the Core keys its rewrite shell off the event name.
        return "PowerShell", recovery_input
    return name, recovery_input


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
    # Omit suppressOutput: qoderclicn replaces returnDisplay with a placeholder when true.
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": message,
        },
    }


def _valid_exit_code(value: object) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool)
        else None
    )


def _is_unset_or_false(value: object) -> bool:
    return value is None or value is False


def _replaceable_shell_slot(envelope: dict, status: str) -> tuple[str, str] | None:
    """Return the replaceable shell text slot when replacement keeps execution facts."""
    if status not in ("success", "error"):
        return None
    if envelope.get("kind") not in (None, "completed", "shell"):
        return None
    if not _is_unset_or_false(envelope.get("interrupted")):
        return None
    if envelope.get("signal") is not None:
        return None
    if not _is_unset_or_false(envelope.get("isImage")):
        return None
    if envelope.get("error") is not None or not _is_unset_or_false(
        envelope.get("isError")
    ):
        return None
    if _contains_multimodal_blocks(envelope):
        return None
    for stream_key in ("stdout", "stderr"):
        stream_val = envelope.get(stream_key)
        if stream_val is not None and not isinstance(stream_val, str):
            return None
    codes = set()
    for key in _EXIT_CODE_KEYS:
        raw_code = envelope.get(key)
        if raw_code is not None:
            if _valid_exit_code(raw_code) is None:
                return None
            codes.add(raw_code)
    # The replacement text can represent only one exit code.
    if len(codes) > 1:
        return None
    stdout = envelope.get("stdout")
    if isinstance(stdout, str) and stdout.startswith("diff --git "):
        return ("stdout", stdout)
    return select_text_field(envelope, ("stdout", "stderr"), 200)


def _is_multimodal_block(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    block_type = item.get("type")
    if not isinstance(block_type, str) or block_type not in _MULTIMODAL_BLOCK_TYPES:
        return False
    return any(
        key in item
        for key in ("data", "mimeType", "resource", "uri", "blob", "source", "url")
    )


def _contains_multimodal_blocks(value: object) -> bool:
    if isinstance(value, list):
        return any(_is_multimodal_block(item) for item in value)
    if isinstance(value, dict) and isinstance(value.get("content"), list):
        return any(_is_multimodal_block(item) for item in value["content"])
    return False


def _is_text_block(item: object) -> bool:
    return (
        isinstance(item, dict)
        and item.get("type") == "text"
        and isinstance(item.get("text"), str)
    )


def _is_content_block_list(value: object) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(_is_text_block(item) or _is_multimodal_block(item) for item in value)
    )


def _normalize_content_blocks(value: object) -> list[dict] | None:
    """Wrap bare omission notices so qoderclicn keeps them and qwencode/flash-cli do not quote them."""
    if not isinstance(value, list):
        return None
    normalized: list[dict] = []
    for item in value:
        if isinstance(item, str):
            text = item
            # flash-cli concatenates text blocks with an empty separator.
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
    cjk = 0
    other = 0
    for character in text:
        if _is_cjk(ord(character)):
            cjk += 1
        else:
            other += 1
    return cjk + (other + 3) // 4


def _delivered_text(value: object) -> str:
    """Project updatedToolOutput through QwenWork's replacementParts() contract."""
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _has_net_benefit(original: str, delivered: str, message: str) -> bool:
    extra_chars = len(message) if message else 0
    extra_tokens = _estimate_tokens(message) if message else 0
    return (
        len(delivered) + extra_chars < len(original)
        and _estimate_tokens(delivered) + extra_tokens < _estimate_tokens(original)
    )


def response(data: dict) -> ToolResult:
    tool = data.get("tool_name", "unknown")
    if not isinstance(tool, str):
        tool = "unknown"
    raw = data.get("tool_response", "")
    value = raw
    if (
        tool in {"mcp_list", "mcp_get", "mcp_call"}
        and isinstance(raw, dict)
        and {"mcp_operation", "mcp_invocation_path"} <= raw.keys()
    ):
        # These desktop events contain telemetry, not the model's tool result.
        skip()
    if isinstance(value, str) and is_skill_file(value):
        skip()
    envelope = value
    is_shell = tool in SHELL_TOOLS
    process = process_result(value) if is_shell else None
    if not is_shell:
        exit_code = None
    elif isinstance(envelope, dict):
        exit_code = extract_exit_code(envelope, data)
    else:
        exit_code = extract_exit_code(None, data)
        if exit_code is None and process is not None:
            exit_code = extract_exit_code(process, None)
    status = result_status(
        data.get("status", ""),
        data.get("is_error") is True
        or (isinstance(raw, dict) and raw.get("isError") is True)
        or (exit_code is not None and exit_code != 0),
        process,
    )
    field = None
    can_replace = True
    if is_shell:
        if isinstance(envelope, dict):
            if (
                "stdout" not in envelope
                and "stderr" not in envelope
                and envelope.get("process") is None
                and envelope.get("error") is None
                and envelope.get("isError") is not True
            ):
                # qwencode managed shell envelopes omit both streams; avoid invoking Core.
                skip()
            # QwenWork's updatedToolOutput replaces the native text slot directly
            # and JSON-stringifies returned objects; select the dominant shell
            # stream and compose any sibling stream / non-zero exit code below.
            field = _replaceable_shell_slot(envelope, status)
            can_replace = field is not None
        elif not isinstance(envelope, str):
            can_replace = False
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
        exit_code=exit_code,
    )


def _compose_shell_text(result: ToolResult, body: str) -> str:
    if result.field is None or not isinstance(result.envelope, dict):
        return body
    primary_key = result.field[0]
    sibling_key = "stderr" if primary_key == "stdout" else "stdout"
    sibling_raw = result.envelope.get(sibling_key)
    sibling = sibling_raw if isinstance(sibling_raw, str) and sibling_raw else ""
    exit_code = result.exit_code
    non_zero = exit_code is not None and exit_code != 0
    if not sibling and not non_zero:
        return body
    if primary_key == "stdout" and sibling:
        parts = [body, f"[stderr]\n{sibling}"]
    elif primary_key == "stderr" and sibling:
        parts = [f"[stdout]\n{sibling}", body]
    else:
        parts = [body]
    if non_zero:
        parts.append(f"[exit code: {exit_code}]")
    return "\n".join(parts)


def response_output(data: dict, result: ToolResult, output: str, message: str) -> dict:
    if not result.replace_output:
        warn(
            "tokenless compress returned an applied result for non-replaceable QwenWork output."
        )
        return diagnostic_output(message)
    if result.field is not None:
        original_text = _compose_shell_text(result, result.field[1])
        updated: object = _compose_shell_text(result, output)
        if not _has_net_benefit(original_text, _delivered_text(updated), message):
            return diagnostic_output(message)
    else:
        original_text = result.content()
        updated = result.replacement(output)
        if updated is None:
            warn("tokenless compress returned non-JSON for a structured slot.")
            return diagnostic_output(message)
        if _is_content_block_list(result.value):
            wrapped = isinstance(updated, list) and any(
                isinstance(i, str) for i in updated
            )
            normalized = _normalize_content_blocks(updated)
            if normalized is None:
                return diagnostic_output(message)
            if not _has_net_benefit(original_text, _delivered_text(normalized), message):
                return diagnostic_output(message)
            if wrapped and not _has_net_benefit(
                "".join(block["text"] for block in result.value),
                "".join(block["text"] for block in normalized),
                message,
            ):
                return diagnostic_output(message)
            updated = normalized
        elif isinstance(result.value, dict) and _is_content_block_list(
            result.value.get("content")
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
            if not _has_net_benefit(original_text, _delivered_text(candidate), message):
                return diagnostic_output(message)
            if wrapped and not _has_net_benefit(
                "".join(block["text"] for block in result.value["content"]),
                "".join(block["text"] for block in normalized),
                message,
            ):
                return diagnostic_output(message)
            updated = candidate
        elif not _has_net_benefit(original_text, _delivered_text(updated), message):
            return diagnostic_output(message)
    specific = {"hookEventName": "PostToolUse", "updatedToolOutput": updated}
    if message:
        specific["additionalContext"] = message
    return {"hookSpecificOutput": specific}
