"""Tokenless lifecycle adapter for Hermes Agent.

PreTool RTK rewriting (``block_and_suggest``) is opt-in and disabled by default
because Hermes cannot rewrite arguments in place. Set
``TOKENLESS_HERMES_PRETOOL_RTK=1`` (or ``true`` / ``yes``) to enable PreTool
command blocking and retry suggestions. PostTool sends the final model-bound
result to Core and applies only the returned disposition. Schema compression is
not available from the Hermes hook surface. Marker-directed recovery uses
Hermes's existing shell tool and the trusted local Tokenless CLI. Tool Ready
remains product-wide hard-disabled.

Activation is controlled by the Hermes plugin system — list ``tokenless`` in
``plugins.enabled`` in ``config.yaml``, or enable via
``hermes plugins enable tokenless``.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import shlex
import sys
from typing import Any

# Resolve shared hook utilities (common/hooks/) with FHS fallback paths.
# Primary: relative path — realpath needed because install.sh symlinks
# __init__.py into ~/.hermes/plugins/, and plain __file__ points to the
# symlink path; resolving .. from the adapter dir hits common/hooks.
# Fallbacks: system and user FHS paths — needed when the plugin bundle is
# *copied* into ~/.hermes/plugins/tokenless/ (e.g. by the anolisa driver)
# instead of symlinked, so the relative path resolves nowhere.  User-scope
# candidates honor XDG_DATA_HOME (anolisa FsLayout::user prefers it over
# ~/.local/share).
#
# Trust model (aligned with codex/scripts/rewrite-hook, bash
# is_trusted_file, and Rust is_trusted_path): system FHS paths are
# unconditional; elsewhere the hooks directory, its parent, and the
# hook_utils.py file itself must be owned by the current user or root and
# must not be world-writable.  A candidate that exists but is rejected or
# incomplete does not stop the search — later candidates are still tried,
# and every rejection reason is kept for the final diagnostic.
_HERE = os.path.dirname(os.path.realpath(__file__))


def _validate_hooks_dir(path: str) -> str | None:
    """Validate a candidate hooks directory for importing hook_utils.

    Returns None when the directory is trusted and contains an importable
    hook_utils.py, otherwise a human-readable rejection reason.
    """
    if not path or not os.path.isabs(path):
        return "not an absolute path"
    real = os.path.realpath(path)
    if not os.path.isdir(real):
        return "directory does not exist"
    module = os.path.join(real, "hook_utils.py")
    if not os.path.isfile(module):
        return "hook_utils.py missing (incomplete or residual install)"
    # System FHS prefixes are always trusted (checked on the realpath so a
    # symlink pointing outside a system prefix cannot bypass the check).
    for prefix in ("/usr/share/", "/usr/local/share/", "/usr/libexec/", "/usr/lib/anolisa/"):
        if real.startswith(prefix):
            return None
    # Outside system prefixes: the hooks dir, its parent, and the module
    # file must be owned by the current uid or root and not world-writable
    # (mirrors bash is_trusted_file / Rust is_trusted_path).
    uid = os.getuid()
    for p in (real, os.path.dirname(real), module):
        try:
            st = os.stat(p)
        except OSError as exc:
            return f"stat failed for {p}: {exc}"
        if st.st_uid != uid and st.st_uid != 0:
            return f"{p} not owned by current user or root (uid {st.st_uid})"
        if st.st_mode & 0o002:
            return f"{p} is world-writable"
    return None


# Symbols that must exist in the shared hook_utils module, paired with the
# exact call shape this adapter uses at its hook entry points.  When a
# candidate passes the trust check but ships an older hook_utils.py (e.g. a
# stale install from a previous adapter version), the candidate is rejected and
# the search continues to later paths.  The lifecycle migration made the Hermes
# adapter a thin Core client, so the required symbols are the Protocol v2
# request builders, the compress runner, and the Retrieve helpers this module
# from-imports at load time.  The remaining load-time imports (resolve_binary,
# SHELL_TOOLS, SKIP_TOOLS, and the local-path constants) predate Protocol v2,
# so every module that ships the v2 API also ships them.  A module missing any
# listed symbol would pass a narrower check and then raise ImportError at the
# top-level from-import, after the candidate search has already ended — with no
# fallback to later complete candidates.
#
# Symbol names alone are not enough: hook_utils has also changed *call
# signatures* while keeping names stable.  ``build_post_tool_request`` took a
# keyword-only ``retrieval_available`` flag until c2c7e580e replaced it with
# the ``recovery`` mapping, so the module shipped by 9f109d559 exports all five
# required symbols yet rejects the ``recovery=`` this adapter passes — the
# plugin would import cleanly and every PostTool request would then die with
# "unexpected keyword argument 'recovery'", again after the candidate search
# has ended and with no fallback.  Each shape is therefore bound with
# :func:`inspect.signature`; the values below are placeholders mirroring the
# real call sites (``bind`` only checks arity and parameter names, so nothing
# is ever called here).
_HOOK_UTILS_CALL_SHAPES: tuple[tuple[str, tuple[Any, ...], dict[str, Any]], ...] = (
    # on_compress_pre_tool:
    #   build_pre_tool_request(args, AGENT_ID, tool_name, "command",
    #                          session_id, tool_call_id,
    #                          replace_arguments=False, block_and_suggest=True)
    (
        "build_pre_tool_request",
        ({}, "", "", "", "", ""),
        {"replace_arguments": False, "block_and_suggest": True},
    ),
    # on_transform_tool_result:
    #   build_post_tool_request(content, AGENT_ID, tool_name, protocol_status,
    #                           content_origin, output_optimization,
    #                           result_kind=..., recovery=..., session_id=...,
    #                           tool_use_id=..., replace_output=True,
    #                           replace_with_text=True, command=...,
    #                           exit_code=...)
    (
        "build_post_tool_request",
        ("", "", "", "", "", ""),
        {
            "result_kind": "tool",
            "recovery": {"kind": "none"},
            "session_id": "",
            "tool_use_id": "",
            "replace_output": True,
            "replace_with_text": True,
            "command": None,
            "exit_code": None,
        },
    ),
    # Both hooks: run_compress(tokenless_bin, request, timeout, operation)
    ("run_compress", ("", {}, 0, ""), {}),
    # on_transform_tool_result: is_tokenless_retrieve_command(tool_name, args)
    ("is_tokenless_retrieve_command", ("", {}), {}),
    # on_transform_tool_result: tokenless_retrieve_command_available()
    ("tokenless_retrieve_command_available", (), {}),
)

_HOOK_UTILS_REQUIRED_SYMBOLS = tuple(name for name, _, _ in _HOOK_UTILS_CALL_SHAPES)


def _restore_cached_hook_utils(saved: Any) -> None:
    """Reinstate the module cached before a trial import, or drop the trial."""
    if saved is not None:
        sys.modules["hook_utils"] = saved
    else:
        sys.modules.pop("hook_utils", None)


def _call_shape_rejection(
    symbol: Any, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> str | None:
    """Return why *symbol* cannot take the adapter call shape, else ``None``."""
    try:
        signature = inspect.signature(symbol)
    except (TypeError, ValueError) as exc:
        return f"{name} is not an introspectable callable ({exc})"
    try:
        signature.bind(*args, **kwargs)
    except TypeError as exc:
        # Name the shape the adapter needs, not only what the module offers:
        # a renamed keyword (retrieval_available -> recovery) reports as a
        # missing argument on some Python versions, which alone would not tell
        # the reader which side of the contract moved.
        return (
            f"{name}{signature} rejects the adapter call shape "
            f"({len(args)} positional, kwargs: {', '.join(sorted(kwargs)) or 'none'}): "
            f"{exc}"
        )
    return None


def _check_api_compat(candidate_dir: str) -> str | None:
    """Trial-import hook_utils from *candidate_dir* and verify its API.

    Returns ``None`` when the module loads, exposes every symbol in
    :data:`_HOOK_UTILS_REQUIRED_SYMBOLS`, and every one of them accepts the
    matching call shape in :data:`_HOOK_UTILS_CALL_SHAPES`; otherwise a
    human-readable rejection reason.  On success the freshly imported module is
    kept in ``sys.modules`` so the subsequent ``from hook_utils import …``
    reuses it rather than a stale cached copy.  On rejection the ``sys.path``
    mutation is cleaned up and the previously cached module (if any) is
    restored so later candidates start from a clean state.
    """
    sys.path.insert(0, candidate_dir)
    saved = sys.modules.pop("hook_utils", None)
    try:
        import hook_utils as _trial  # type: ignore[import-not-found]

        missing = [s for s in _HOOK_UTILS_REQUIRED_SYMBOLS if not hasattr(_trial, s)]
        if missing:
            _restore_cached_hook_utils(saved)
            return f"API mismatch: missing {', '.join(missing)}"
        mismatched = []
        for name, args, kwargs in _HOOK_UTILS_CALL_SHAPES:
            reason = _call_shape_rejection(getattr(_trial, name), name, args, kwargs)
            if reason is not None:
                mismatched.append(reason)
        if mismatched:
            _restore_cached_hook_utils(saved)
            return "API mismatch: " + "; ".join(mismatched)
        # Success — keep the freshly imported module in sys.modules.
        return None
    except Exception as exc:
        _restore_cached_hook_utils(saved)
        return f"import failed: {exc}"
    finally:
        sys.path.pop(0)


def _resolve_hook_utils() -> tuple[str, list[str]]:
    """Locate a trusted shared hooks directory and make it importable.

    Returns ``(resolved_path, candidate_list)``.  The resolved path is
    inserted at the front of ``sys.path`` so the shared ``hook_utils``
    module can be imported.  Raises :exc:`ImportError` when no candidate
    passes both the trust policy and the API compatibility check.
    """
    # Resolve real home from passwd DB for user-install fallback path
    # (NOT $HOME — env-controllable).
    try:
        import pwd as _pwd

        real_home = _pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):
        real_home = ""
    if not os.path.isabs(real_home):
        real_home = ""

    candidates = [
        # Source-tree / symlink install.
        os.path.join(_HERE, "..", "common", "hooks"),
        "/usr/share/anolisa/adapters/tokenless/common/hooks",  # RPM system
        "/usr/local/share/anolisa/adapters/tokenless/common/hooks",  # Manual system
    ]
    # XDG user data dir first (anolisa FsLayout::user precedence), then the
    # passwd-home default. XDG_DATA_HOME is env-controllable, but candidates
    # still pass the full ownership/permission validation above.
    xdg_data = os.environ.get("XDG_DATA_HOME", "")
    if xdg_data and os.path.isabs(xdg_data):
        candidates.append(os.path.join(xdg_data, "tokenless", "adapters", "common", "hooks"))
        candidates.append(
            os.path.join(xdg_data, "anolisa", "adapters", "tokenless", "common", "hooks")
        )
    if real_home:
        candidates.append(
            os.path.join(real_home, ".local", "share", "tokenless", "adapters", "common", "hooks")
        )
        candidates.append(
            os.path.join(
                real_home, ".local", "share", "anolisa", "adapters", "tokenless", "common", "hooks"
            )
        )

    rejections: list[str] = []
    for candidate in candidates:
        reason = _validate_hooks_dir(candidate)
        if reason is not None:
            rejections.append(f"  - {candidate}: {reason}")
            continue
        # Trust check passed — verify API compat (version mismatch guard).
        resolved = os.path.realpath(candidate)
        api_reason = _check_api_compat(resolved)
        if api_reason is not None:
            rejections.append(f"  - {candidate}: {api_reason}")
            continue
        sys.path.insert(0, resolved)
        return resolved, candidates

    raise ImportError(
        "tokenless: no trusted shared hook_utils module (common/hooks/) found.\n"
        "Candidates checked (in order):\n" + "\n".join(rejections) + "\n"
        "Note: a candidate may be rejected by the trust policy (ownership or "
        "permissions) even though the path exists — see the reason next to "
        "each path. Install the tokenless common hooks (anolisa install "
        "tokenless) or re-run adapters/tokenless/hermes/scripts/install.sh "
        "from a complete adapter tree."
    )


_HOOK_UTILS_RESOLVED, _HOOK_UTILS_CANDIDATES = _resolve_hook_utils()

from hook_utils import (
    _TOKENLESS_FALLBACK,
    _TOKENLESS_LOCAL_LIB,
    _TOKENLESS_LOCAL_SHARE,
)
from hook_utils import SHELL_TOOLS as _SHELL_TOOLS_SHARED
from hook_utils import SKIP_TOOLS as _SKIP_TOOLS_SHARED
from hook_utils import (
    build_post_tool_request,
    build_pre_tool_request,
    is_tokenless_retrieve_command,
    resolve_binary,
    run_compress,
    tokenless_retrieve_command_available,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

AGENT_ID = "hermes-agent"
_COMPRESS_TIMEOUT_SECONDS = 8

_SKIP_TOOLS: set[str] = _SKIP_TOOLS_SHARED | {
    "session_search",
    "list_sessions",
}

# Use shared SHELL_TOOLS directly - all tools (including "terminal") are now
# defined in the unified tool_categories.json
_SHELL_TOOLS: set[str] = _SHELL_TOOLS_SHARED

# ---------------------------------------------------------------------------
# Binary resolution (thin wrapper over shared cached resolve_binary)
# ---------------------------------------------------------------------------

def _resolve_binary(name: str, fallback: str) -> str | None:
    """Resolve binary with hermes-specific fallback paths (cached via shared)."""
    local_bin = os.path.join(os.path.expanduser("~"), ".local", "bin", name)
    return resolve_binary(name, fallback, local_bin, _TOKENLESS_LOCAL_LIB, _TOKENLESS_LOCAL_SHARE)


def _have(name: str, fallback: str) -> bool:
    return _resolve_binary(name, fallback) is not None


def _extract_hermes_exit_code(parsed: dict[str, Any]) -> int | None:
    """Return the integer ``exit_code`` from a Hermes terminal envelope."""
    value = parsed.get("exit_code")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse_json(text: str) -> Any:
    """Return the decoded JSON document, or ``None`` when *text* is not JSON."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _terminal_failed(result: str) -> bool:
    """Report a non-zero ``exit_code`` in a Hermes terminal envelope."""
    parsed = _parse_json(result)
    return isinstance(parsed, dict) and _extract_hermes_exit_code(parsed) not in (None, 0)


def _can_replace(structured: dict | list | None, output: Any, *, lossless: bool) -> bool:
    """Check that *output* can stand in for the result Hermes returned.

    Hermes applies any string, so a blank one would erase the result, and a
    JSON result has to keep its container type and top-level fields. With
    *lossless*, every value has to survive.
    """
    if not isinstance(output, str) or not output.strip():
        return False
    if structured is None:
        return True
    replacement = _parse_json(output)
    if lossless:
        return replacement == structured
    if isinstance(structured, dict):
        return isinstance(replacement, dict) and structured.keys() <= replacement.keys()
    return isinstance(replacement, list)


def _with_error_context(result: str, context: str) -> str | None:
    """Add a Core diagnostic to a failed result without breaking its JSON."""
    parsed = _parse_json(result)
    if parsed is None:
        return f"{result}\n\n{context}"
    # Only an object has room for another field. Splice it into the original
    # text, so every host field keeps its exact spelling.
    if not isinstance(parsed, dict) or "additional_context" in parsed:
        return None
    body = result.rstrip()[:-1].rstrip()
    separator = ", " if parsed else ""
    field = json.dumps({"additional_context": context}, ensure_ascii=False)[1:]
    return f"{body}{separator}{field}"


def _parse_protocol_result(result: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(result)
    except (json.JSONDecodeError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _protocol_status(status: Any, result: str, *, is_shell: bool = True) -> str | None:
    """Map Hermes status, deriving it for hosts that omit the field."""
    if isinstance(status, str) and status:
        return {
            "ok": "success",
            "success": "success",
            "error": "error",
            "blocked": "denied",
            "denied": "denied",
            "interrupted": "interrupted",
        }.get(status.lower())
    if status not in (None, ""):
        return None
    parsed = _parse_protocol_result(result)
    if parsed is None:
        return "success"
    if parsed.get("error"):
        return "error"
    if not is_shell:
        return "success"
    exit_code = _extract_hermes_exit_code(parsed)
    return "error" if exit_code is not None and exit_code != 0 else "success"


def _content_origin(tool_name: str, args: Any) -> str:
    if tool_name in _SKIP_TOOLS:
        return "file_content"
    if tool_name in _SHELL_TOOLS:
        return "command_output"
    return "api_response"


def _output_optimization(args: Any) -> str:
    """Recognize the attributed RTK wrapper in the command Hermes executed."""
    if not isinstance(args, dict):
        return "none"
    command = args.get("command")
    if not isinstance(command, str):
        return "none"
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return "none"
    for index, token in enumerate(tokens):
        wrapper = tokens[index : index + 5]
        if len(wrapper) < 5 or token != "env":
            continue
        executable = index + 5
        if (
            executable + 1 < len(tokens)
            and tokens[executable].startswith("TOKENLESS_RTK_RUN_ID=")
            and tokens[executable + 1].startswith("TOKENLESS_RTK_ORDINAL=")
        ):
            executable += 2
        if (
            wrapper[1] == f"TOKENLESS_AGENT_ID={AGENT_ID}"
            and wrapper[2].startswith("TOKENLESS_SESSION_ID=")
            and wrapper[3].startswith("TOKENLESS_TOOL_USE_ID=")
            and wrapper[4].startswith("TOKENLESS_DATA_DIR=")
            and executable + 1 < len(tokens)
            and os.path.basename(tokens[executable]) in ("tokenless", "tokenless.exe")
            and tokens[executable + 1] == "rtk"
        ):
            return "rtk"
    return "none"


# ---------------------------------------------------------------------------
# Hook callbacks
# ---------------------------------------------------------------------------


def on_session_start(**kwargs: Any) -> None:
    """Record session mapping for stats context."""
    session_id = kwargs.get("session_id", "")
    if session_id:
        os.environ["TOKENLESS_SESSION_ID"] = str(session_id)
        logger.debug("tokenless: session_start session_id=%s", session_id)


def _pre_tool_rtk_enabled() -> bool:
    """Return whether opt-in PreTool RTK blocking/suggestions are enabled."""
    return os.environ.get("TOKENLESS_HERMES_PRETOOL_RTK", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def on_pre_tool_call(
    tool_name: str = "",
    args: Any = None,
    task_id: str = "",
    session_id: str = "",
    tool_call_id: str = "",
    **kwargs: Any,
) -> dict[str, str] | None:
    """Ask Core for an RTK rewrite and translate it to a Hermes block."""
    if not _pre_tool_rtk_enabled():
        return None
    if tool_name not in _SHELL_TOOLS or not isinstance(args, dict):
        return None
    tokenless_bin = _resolve_binary("tokenless", _TOKENLESS_FALLBACK)
    if not tokenless_bin:
        return None
    request = build_pre_tool_request(
        args,
        AGENT_ID,
        tool_name,
        "command",
        str(session_id),
        str(tool_call_id),
        replace_arguments=False,
        block_and_suggest=True,
    )
    result = run_compress(tokenless_bin, request, _COMPRESS_TIMEOUT_SECONDS, "pre_tool")
    if not isinstance(result, dict):
        return None
    rewritten_args = result.get("arguments")
    rewritten = rewritten_args.get("command") if isinstance(rewritten_args, dict) else None
    if (
        result.get("action") != "block_and_suggest"
        or result.get("output_optimization") != "rtk"
        or not isinstance(rewritten, str)
        or rewritten == args.get("command")
    ):
        return None
    logger.info("tokenless: Core rewrote %s", tool_name)
    return {
        "action": "block",
        "message": f"[tokenless:rewrite] Re-execute as: {rewritten}",
    }


def on_transform_tool_result(
    tool_name: str = "",
    args: Any = None,
    result: str = "",
    task_id: str = "",
    session_id: str = "",
    tool_call_id: str = "",
    duration_ms: int = 0,
    status: str = "",
    **kwargs: Any,
) -> str | None:
    """Send one final Hermes result to Core and apply its disposition."""
    if not isinstance(result, str):
        return None
    protocol_status = _protocol_status(status, result, is_shell=tool_name in _SHELL_TOOLS)
    if protocol_status is None:
        return None
    # Hermes derives "ok" from an empty `error` field alone, so a terminal
    # command that exits non-zero or times out still arrives as "ok". Only
    # `terminal` reports its own failure this way: `process` returns the exit
    # code of the process it inspects or kills.
    if protocol_status == "success" and tool_name == "terminal" and _terminal_failed(result):
        protocol_status = "error"
    tokenless_bin = _resolve_binary("tokenless", _TOKENLESS_FALLBACK)
    if not tokenless_bin:
        return None
    output_optimization = _output_optimization(args)
    is_retrieve_cmd = is_tokenless_retrieve_command(tool_name, args)
    retrieve_result = protocol_status == "success" and is_retrieve_cmd

    # Hermes's terminal tool returns a JSON envelope whose `output` field is
    # the model-visible command output. Compress that field for both success
    # and error when `output` carries the text and `error` is absent; when a
    # failure reports `error` with empty/no output, disable replacement and
    # preserve the error field cleanly.
    shell_envelope = None
    content = result
    exit_code: int | None = None
    replace_output = True
    content_origin = _content_origin(tool_name, args)
    # Core reports a plain file print (`cat page.html`) as file_read from the
    # command line, so the page stays verbatim while data still compresses.
    command = None
    if isinstance(args, dict) and content_origin == "command_output":
        command = args.get("command")
    if protocol_status in ("success", "error") and tool_name in _SHELL_TOOLS:
        parsed_result = _parse_protocol_result(result)
        if parsed_result is not None:
            exit_code = _extract_hermes_exit_code(parsed_result)
            raw_output = parsed_result.get("output")
            raw_error = parsed_result.get("error")
            if (
                isinstance(raw_output, str)
                and raw_error is None
                and (protocol_status == "success" or bool(raw_output))
            ):
                shell_envelope = parsed_result
                content = raw_output
            elif protocol_status == "error":
                replace_output = False

    # Hermes reads fields such as `bytes_written`, `success`, and `exit_code`
    # from the transformed string, so a JSON result has to stay JSON.
    structured = _parse_json(result) if shell_envelope is None else None
    if not isinstance(structured, (dict, list)):
        structured = None
    # Hermes rebuilds its todo list from the last result in the conversation,
    # so an omitted entry would be lost for good.
    lossless = tool_name == "todo"

    request = build_post_tool_request(
        content,
        AGENT_ID,
        tool_name,
        protocol_status,
        content_origin,
        output_optimization,
        result_kind="retrieve" if retrieve_result else "tool",
        recovery={
            "kind": (
                "shell"
                if (
                    replace_output
                    and (
                        protocol_status == "success"
                        or (protocol_status == "error" and exit_code is not None)
                    )
                    and output_optimization == "none"
                    and not is_retrieve_cmd
                    and not lossless
                    and tokenless_retrieve_command_available()
                )
                else "none"
            )
        },
        session_id=str(session_id),
        tool_use_id=str(tool_call_id),
        replace_output=replace_output,
        replace_with_text=replace_output and structured is None,
        command=command if isinstance(command, str) else None,
        exit_code=exit_code,
    )
    response = run_compress(tokenless_bin, request, _COMPRESS_TIMEOUT_SECONDS, "post_tool")
    if not isinstance(response, dict):
        return None
    additional_context = response.get("additional_context")
    has_context = isinstance(additional_context, str) and bool(additional_context)
    applied = response.get("disposition") == "applied"
    if applied and not _can_replace(structured, response.get("output"), lossless=lossless):
        return None
    if applied:
        output = response.get("output")
        if isinstance(output, str):
            logger.info("tokenless: Core optimized %s", tool_name)
            if shell_envelope is not None:
                shell_envelope["output"] = output
                return json.dumps(shell_envelope, ensure_ascii=False)
            return output
        return None
    if response.get("disposition") == "tool_error":
        if has_context:
            return _with_error_context(result, additional_context)
    return None


# ---------------------------------------------------------------------------
# Plugin entry point
# ---------------------------------------------------------------------------


def register(ctx: Any) -> None:
    """Register all tokenless hooks with the Hermes plugin system."""

    ctx.register_hook("on_session_start", on_session_start)
    pretool_rtk = _pre_tool_rtk_enabled()
    if pretool_rtk:
        ctx.register_hook("pre_tool_call", on_pre_tool_call)
    ctx.register_hook("transform_tool_result", on_transform_tool_result)

    features = (
        (["pre-tool", "post-tool"] if pretool_rtk else ["post-tool"])
        if _have("tokenless", _TOKENLESS_FALLBACK)
        else []
    )
    logger.info(
        "tokenless: Hermes plugin registered — active features: %s",
        ", ".join(features) if features else "none (install tokenless binary)",
    )
