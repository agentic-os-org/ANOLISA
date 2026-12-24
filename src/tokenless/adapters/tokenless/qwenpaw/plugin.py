"""Tokenless plugin for QwenPaw.

Registers one AgentScope middleware that runs the complete Tokenless lifecycle
in-process through ``anolisa_tokenless.TokenlessSdk``: tool schema compression
before each model call, RTK command rewriting before ``execute_shell_command``,
tool result compression after every tool call, and a marker-authorized
``tokenless_retrieve`` tool.

QwenPaw imports this file once at install time before the plugin's
``requirements.txt`` is installed, so ``anolisa_tokenless`` is imported inside
``register`` rather than at module level. Explicit file-reading, media-viewing,
and context-recall built-ins pass through untouched as ``file_content``,
``execute_shell_command`` routes to ``command_output`` with PreTool RTK
rewriting, and every other tool (remaining built-ins, MCP tools, skills, and
custom plugins) defaults to ``api_response`` without PreTool RTK rewriting,
matching the other Tokenless host adapters.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any

from agentscope.message import TextBlock, ToolResultState
from agentscope.middleware import MiddlewareBase
from agentscope.tool import ToolChunk, ToolResponse

logger = logging.getLogger(__name__)

AGENT_ID = "qwenpaw"
STATE_KEY = "anolisa_tokenless"
RETRIEVE_TOOL = "tokenless_retrieve"
RETRIEVE_DECLARATION = {
    "type": "function",
    "function": {
        "name": RETRIEVE_TOOL,
        "description": (
            "Restore omitted content when needed. Pass only the 24-character hash "
            "from a visible Tokenless recovery instruction, not the whole instruction."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "hash_or_marker": {
                    "type": "string",
                    "description": (
                        "The 24-character hash from a visible recovery instruction; "
                        "historical Tokenless markers are also accepted"
                    ),
                }
            },
            "required": ["hash_or_marker"],
            "additionalProperties": False,
        },
    },
}

# Explicit non-default tool name -> (content_origin wire value, RTK command
# field) contracts for QwenPaw 2.2.x. File readers, media viewers, and
# QwenPaw's own history/context recall tools stay on `file_content` so Core
# passes them through untouched (preserving verbatim file anchors for
# `edit_file` and avoiding re-compressing recall output). Every other tool
# falls through to `_DEFAULT_CONTRACT` (`api_response`, no PreTool RTK),
# matching Claude Code, OpenCode, Qoder, Hermes, OpenClaw, and DeepSeek
# Harness without inspecting `agent.toolkit` or assuming a POSIX shell contract
# for third-party MCP or plugin tools.
_CONTRACTS: dict[str, tuple[str, str | None]] = {
    "execute_shell_command": ("command_output", "command"),
    **{
        name: ("file_content", None)
        for name in (
            "read_file",
            "migration_compat_read_file",
            "recall_context",
            "recall_history",
            "recall_history_python",
            "view_image",
            "view_video",
            "view_audio",
        )
    },
}
# Unlisted tools (other built-ins, Driver/native MCP tools, skills, and custom
# plugins) route to `api_response` with no PreTool RTK command field. Unlike
# QwenWork's explicit built-in workspace-shell MCP allowlist, third-party tools
# do not guarantee a POSIX shell contract, and Core leaves plain text and source
# code untouched under `api_response`.
_DEFAULT_CONTRACT: tuple[str, str | None] = ("api_response", None)

# Every name the middleware and the retrieve tool import from
# anolisa_tokenless. A released wheel that predates one of them imports fine
# at registration and would fail at the first model call instead, so the
# plugin refuses to register against such a wheel.
_REQUIRED_SDK_NAMES = (
    "Attribution",
    "BeforeModelCapabilities",
    "BeforeModelRequest",
    "ContentOrigin",
    "OutputOptimization",
    "PostToolCapabilities",
    "PostToolRequest",
    "PreToolAction",
    "PreToolCapabilities",
    "PreToolRequest",
    "RecoveryMethod",
    "ResultKind",
    "RetrieveRequest",
    "TokenlessConfig",
    "TokenlessError",
    "TokenlessSdk",
    "ToolResultStatus",
)

# Keyword arguments this plugin passes to each SDK constructor it calls. A
# released wheel that renames or drops one of them still imports and still
# exposes the class, so the name check alone passes and the middleware dies
# with a TypeError on the first model or tool call -- which is exactly how a
# wheel built before ``PostToolRequest.command`` reached users as a runtime
# crash instead of an install-time refusal.
_REQUIRED_SDK_FIELDS = {
    "BeforeModelCapabilities": ("recovery", "replace_tools"),
    "BeforeModelRequest": (
        "attribution",
        "capabilities",
        "tools",
        "visible_context",
    ),
    "PostToolCapabilities": ("recovery", "replace_output", "replace_with_text"),
    "PostToolRequest": (
        "attribution",
        "capabilities",
        "command",
        "content",
        "content_origin",
        "exit_code",
        "output_optimization",
        "result_kind",
        "status",
        "tool_name",
    ),
    "PreToolCapabilities": ("block_and_suggest", "replace_arguments"),
    "PreToolRequest": (
        "arguments",
        "attribution",
        "capabilities",
        "command_field",
        "tool_name",
    ),
    "TokenlessConfig": ("data_dir", "retrieve_tool_name", "rtk_enabled"),
}


def _decode_tool_arguments(raw: Any, tool_name: str) -> dict[str, Any]:
    """Decode tool arguments, treating deeply nested JSON as malformed."""
    try:
        arguments = json.loads(raw)
    except (json.JSONDecodeError, TypeError, RecursionError):
        raise ValueError(f"{tool_name} arguments must be a JSON object") from None
    if not isinstance(arguments, dict):
        raise TypeError(f"{tool_name} arguments must be a JSON object")
    return arguments


def _serialize_visible_context(messages: Any) -> str:
    """Serialize model messages without letting deep or cyclic values escape.

    A whole-value json.dumps keeps the existing JSON string for normal message
    lists. When that fails, each message is serialized on its own so one
    pathological element cannot drop markers carried by its healthy neighbors;
    an element that still cannot be serialized falls back to repr() and then
    to an empty string.
    """
    try:
        return json.dumps(messages, ensure_ascii=False, default=str)
    except Exception:
        logger.debug(
            "tokenless: visible_context json.dumps failed; serializing per message",
            exc_info=True,
        )
    if isinstance(messages, (list, tuple)):
        parts = []
        for message in messages:
            try:
                parts.append(json.dumps(message, ensure_ascii=False, default=str))
            except Exception:
                try:
                    parts.append(repr(message))
                except Exception:
                    parts.append("")
        return "\n".join(parts)
    try:
        return repr(messages)
    except Exception:
        return ""


def _missing_sdk_surface(sdk: Any) -> list[str]:
    """Members of ``sdk`` this plugin needs but the installed wheel lacks.

    Reports missing module attributes as bare names and constructor arguments
    this plugin cannot pass as ``Class.field``. Every field is handed over by
    keyword, so a parameter declared positional-only is unpassable and reported
    exactly like an absent one -- including when the same constructor also takes
    ``**kwargs``, which absorbs only the names it does not declare. A constructor
    whose signature cannot be introspected is left alone: this guard must never
    be the reason a compatible wheel is refused.
    """
    missing = [name for name in _REQUIRED_SDK_NAMES if not hasattr(sdk, name)]
    for class_name, fields in _REQUIRED_SDK_FIELDS.items():
        constructor = getattr(sdk, class_name, None)
        if constructor is None:
            continue  # already reported as a missing name
        try:
            parameters = inspect.signature(constructor).parameters
        except (TypeError, ValueError):
            continue
        # ``**kwargs`` covers only the names a signature does not declare, so it
        # is no excuse to skip the class: a field declared positional-only can
        # never receive the keyword this plugin passes, however permissive the
        # rest of the signature is.
        takes_any_keyword = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        positional_only = {
            name
            for name, parameter in parameters.items()
            if parameter.kind is inspect.Parameter.POSITIONAL_ONLY
        }
        missing.extend(
            f"{class_name}.{field}"
            for field in fields
            if field in positional_only
            or (field not in parameters and not takes_any_keyword)
        )
    return missing


_FAILED_SHELL_HEADER_RE = re.compile(
    r"^(Command failed with exit code (-?\d+)\.)(?:\n(.*))?$",
    re.DOTALL,
)
_NO_STDOUT_SUCCESS_PREFIX = "Command executed successfully (no output).\n[stderr]\n"
_STDERR_SECTION_SEP = "\n[stderr]\n"


def _unwrap_qwenpaw_shell_text(
    text: str,
) -> tuple[int | None, str, Callable[[str], str] | None]:
    """Parse QwenPaw's ``execute_shell_command`` text framing.

    Returns ``(exit_code, core_content, recompose)`` where ``recompose`` is
    ``None`` when *text* carries no framing wrapper that needs re-attachment.

    Failure envelopes (``Command failed with exit code N.`` followed by no body
    or a ``[stdout]\\n`` / ``[stderr]\\n`` stream section) pass the entire body
    to Core's error branch together with ``exit_code`` so stderr diagnostics
    remain visible to error classification, whereas exit-0 envelopes detach any
    trailing ``[stderr]`` section before compressing stdout and re-attach it
    untouched afterwards.
    """
    failed = _FAILED_SHELL_HEADER_RE.match(text)
    if failed is not None:
        header = failed.group(1)
        exit_code = int(failed.group(2))
        body = failed.group(3)
        if not body:
            return exit_code, text, None
        if body.startswith(("[stdout]\n", "[stderr]\n")):
            return exit_code, body, lambda compressed: f"{header}\n{compressed}"

    if text.startswith(_NO_STDOUT_SUCCESS_PREFIX):
        stderr_only = text[len(_NO_STDOUT_SUCCESS_PREFIX) :]
        if stderr_only:
            return (
                None,
                stderr_only,
                lambda compressed: f"{_NO_STDOUT_SUCCESS_PREFIX}{compressed}",
            )
        return None, text, None

    if _STDERR_SECTION_SEP in text:
        stdout_part, stderr_part = text.rsplit(_STDERR_SECTION_SEP, 1)
        if stdout_part:
            return (
                None,
                stdout_part,
                lambda compressed: f"{compressed}{_STDERR_SECTION_SEP}{stderr_part}",
            )

    return None, text, None


_SDKS: dict[str, Any] = {}


def _sdk_for(data_dir: str) -> Any:
    sdk = _SDKS.get(data_dir)
    if sdk is None:
        from anolisa_tokenless import TokenlessConfig, TokenlessSdk

        sdk = TokenlessSdk(
            TokenlessConfig(
                data_dir=data_dir, rtk_enabled=True, retrieve_tool_name=RETRIEVE_TOOL
            )
        )
        _SDKS[data_dir] = sdk
    return sdk


class TokenlessMiddleware(MiddlewareBase):
    """Apply the Tokenless lifecycle to one QwenPaw agent request."""

    def __init__(self, sdk: Any, data_dir: str) -> None:
        self.sdk = sdk
        self.data_dir = data_dir
        self.post_tool_failures = 0

    async def on_model_call(
        self,
        agent: Any,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., Any],
    ) -> Any:
        from anolisa_tokenless import (
            Attribution,
            BeforeModelCapabilities,
            BeforeModelRequest,
            RecoveryMethod,
        )

        tools = [
            tool
            for tool in input_kwargs["tools"]
            if tool.get("function", {}).get("name") != RETRIEVE_TOOL
        ]
        transformed = await self.sdk.before_model(
            BeforeModelRequest(
                tools=tuple(tools),
                visible_context=_serialize_visible_context(input_kwargs["messages"]),
                capabilities=BeforeModelCapabilities(
                    replace_tools=True, recovery=RecoveryMethod.tool(RETRIEVE_TOOL)
                ),
                attribution=Attribution(AGENT_ID, agent.state.session_id),
            )
        )
        middle_context = getattr(agent.state, "middle_context", None)
        if middle_context is None:
            middle_context = {}
            agent.state.middle_context = middle_context
        middle_context[STATE_KEY] = {
            "visible_markers": sorted(transformed.visible_markers),
            "agent_id": AGENT_ID,
            "data_dir": self.data_dir,
        }
        tools = list(transformed.tools)
        tools.append(RETRIEVE_DECLARATION)
        return await next_handler(**{**input_kwargs, "tools": tools})

    async def on_acting(
        self,
        agent: Any,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., AsyncGenerator[Any, None]],
    ) -> AsyncGenerator[Any, None]:
        from anolisa_tokenless import (
            Attribution,
            OutputOptimization,
            PreToolAction,
            PreToolCapabilities,
            PreToolRequest,
        )

        source = input_kwargs["tool_call"]
        if source.name == RETRIEVE_TOOL:
            async for item in next_handler(**input_kwargs):
                yield item
            return

        origin, command_field = _CONTRACTS.get(source.name, _DEFAULT_CONTRACT)
        attribution = Attribution(AGENT_ID, agent.state.session_id, source.id)
        optimization = OutputOptimization.NONE
        forwarded = source
        command = None
        if command_field is not None:
            try:
                arguments = _decode_tool_arguments(source.input, source.name)
            except (TypeError, ValueError):
                # The host (agentscope 2.x) repairs malformed tool
                # arguments upstream, but the raw string still reaches the
                # middleware; raising here kills the whole agent reply.
                # Fail open: forward the call untransformed and keep
                # lossless-only output handling.
                logger.debug("Invalid arguments for %s (%s), using lossless output", source.name, source.id)
                async for item in next_handler(**input_kwargs):
                    if isinstance(item, ToolResponse):
                        yield await self._after_response(
                            item,
                            source.name,
                            origin,
                            OutputOptimization.NONE,
                            attribution,
                            None,
                            recovery_allowed=False,
                        )
                    else:
                        yield item
                return
            transformed = await self.sdk.pre_tool(
                PreToolRequest(
                    tool_name=source.name,
                    arguments=arguments,
                    command_field=command_field,
                    capabilities=PreToolCapabilities(
                        replace_arguments=True, block_and_suggest=False
                    ),
                    attribution=attribution,
                )
            )
            if transformed.action is PreToolAction.BLOCK_AND_SUGGEST:
                raise RuntimeError(
                    "Core returned block_and_suggest without host capability"
                )
            optimization = transformed.output_optimization
            forwarded = source.model_copy(
                update={
                    "input": json.dumps(
                        transformed.arguments,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                }
            )
            command = transformed.arguments.get(command_field)
        async for item in next_handler(**{**input_kwargs, "tool_call": forwarded}):
            if isinstance(item, ToolResponse):
                yield await self._after_response(
                    item,
                    source.name,
                    origin,
                    optimization,
                    attribution,
                    command if isinstance(command, str) else None,
                )
            else:
                yield item

    async def _after_response(
        self,
        response: ToolResponse,
        tool_name: str,
        origin: str,
        optimization: Any,
        attribution: Any,
        command: str | None,
        *,
        recovery_allowed: bool = True,
    ) -> ToolResponse:
        from anolisa_tokenless import (
            ContentOrigin,
            OutputOptimization,
            PostToolCapabilities,
            PostToolRequest,
            RecoveryMethod,
            ResultKind,
            ToolResultStatus,
        )

        base_status = {
            ToolResultState.SUCCESS: ToolResultStatus.SUCCESS,
            ToolResultState.ERROR: ToolResultStatus.ERROR,
            ToolResultState.INTERRUPTED: ToolResultStatus.INTERRUPTED,
            ToolResultState.DENIED: ToolResultStatus.DENIED,
        }[response.state]
        is_shell_output = (
            origin == "command_output" and base_status is ToolResultStatus.SUCCESS
        )
        content = list(response.content)
        extra_context: str | None = None
        for index, block in enumerate(content):
            if not isinstance(block, TextBlock):
                continue
            exit_code: int | None = None
            core_content = block.text
            recompose: Callable[[str], str] | None = None
            block_status = base_status
            if is_shell_output:
                exit_code, core_content, recompose = _unwrap_qwenpaw_shell_text(
                    block.text
                )
                if exit_code is not None and exit_code != 0:
                    block_status = ToolResultStatus.ERROR
            # Recoverable compression needs the static retrieve tool; RTK output
            # and failed results without a known shell exit code stay lossless-only.
            recovery = (
                RecoveryMethod.tool(RETRIEVE_TOOL)
                if recovery_allowed
                and (
                    block_status is ToolResultStatus.SUCCESS
                    or (
                        block_status is ToolResultStatus.ERROR
                        and exit_code is not None
                    )
                )
                and optimization == OutputOptimization.NONE
                else RecoveryMethod()
            )
            try:
                transformed = await self.sdk.post_tool(
                    PostToolRequest(
                        result_kind=ResultKind.TOOL,
                        tool_name=tool_name,
                        content=core_content,
                        status=block_status,
                        content_origin=ContentOrigin(origin),
                        output_optimization=optimization,
                        capabilities=PostToolCapabilities(
                            replace_output=True,
                            recovery=recovery,
                            replace_with_text=True,
                        ),
                        attribution=attribution,
                        command=command,
                        exit_code=exit_code,
                    )
                )
            except Exception:
                # A compression failure must not turn a successful host tool
                # response into an agent error or partially rewrite its blocks.
                self.post_tool_failures += 1
                logger.exception(
                    "tokenless: post_tool failed for %s; preserving original result "
                    "(failures=%d)",
                    tool_name,
                    self.post_tool_failures,
                )
                return response
            extra_context = extra_context or transformed.additional_context
            if transformed.output != core_content:
                if recompose is None:
                    content[index] = block.model_copy(
                        update={"text": transformed.output}
                    )
                elif transformed.output.strip():
                    candidate_text = recompose(transformed.output)
                    if len(candidate_text) < len(block.text):
                        content[index] = block.model_copy(
                            update={"text": candidate_text}
                        )
        if extra_context is not None:
            content.append(TextBlock(text=extra_context))
        if content == response.content:
            return response
        return response.model_copy(update={"content": content})


def _factory(ctx: Any, agent_config: Any) -> TokenlessMiddleware:
    del agent_config
    # TokenlessConfig rejects relative data directories.
    configured = os.environ.get("TOKENLESS_DATA_DIR")
    if configured:
        configured_path = Path(configured).expanduser()
        if not configured_path.is_absolute():
            raise ValueError("TOKENLESS_DATA_DIR must be absolute")
        data_dir = str(configured_path.resolve())
    else:
        data_dir = str(Path(ctx.workspace.workspace_dir).expanduser().resolve() / ".tokenless")
    return TokenlessMiddleware(_sdk_for(data_dir), data_dir)


async def tokenless_retrieve(hash_or_marker: str) -> ToolChunk:
    """Restore omitted content behind a visible Tokenless recovery instruction.

    Args:
        hash_or_marker: The 24-character hash from a visible recovery
            instruction; historical <<tokenless:HASH>> markers are accepted.
    """
    from anolisa_tokenless import Attribution, RetrieveRequest, TokenlessError
    from qwenpaw.config.context import get_current_agent_state

    state = get_current_agent_state()
    middle_context = getattr(state, "middle_context", None) if state else None
    saved = middle_context.get(STATE_KEY) if middle_context is not None else None
    if not saved:
        return ToolChunk(
            content=[TextBlock(text="Tokenless has no marker state for this session")],
            state=ToolResultState.ERROR,
        )
    try:
        response = await _sdk_for(saved["data_dir"]).retrieve(
            RetrieveRequest(
                hash_or_marker,
                frozenset(saved["visible_markers"]),
                Attribution(saved["agent_id"], state.session_id),
            )
        )
    except TokenlessError as error:
        return ToolChunk(
            content=[TextBlock(text=str(error))], state=ToolResultState.ERROR
        )
    return ToolChunk(
        content=[TextBlock(text=response.payload)], state=ToolResultState.SUCCESS
    )


class TokenlessPlugin:
    """QwenPaw plugin entry point."""

    def register(self, api: Any) -> None:
        import anolisa_tokenless

        manifest = json.loads(
            (Path(__file__).parent / "plugin.json").read_text(encoding="utf-8")
        )
        missing = _missing_sdk_surface(anolisa_tokenless)
        if missing:
            logger.error(
                "tokenless: anolisa_tokenless %s lacks %s required by plugin %s; "
                "install the anolisa_tokenless wheel from the tokenless/v%s release "
                "into QwenPaw's Python environment. Tokenless stays disabled.",
                anolisa_tokenless.__version__,
                ", ".join(missing),
                manifest["version"],
                manifest["version"],
            )
            return
        if anolisa_tokenless.__version__ != manifest["version"]:
            logger.warning(
                "tokenless: plugin %s runs against anolisa_tokenless %s",
                manifest["version"],
                anolisa_tokenless.__version__,
            )
        api.register_middleware(_factory, priority=100)
        api.register_tool(
            tool_name=RETRIEVE_TOOL,
            tool_func=tokenless_retrieve,
            description="Restore content behind a Tokenless marker",
            enabled=True,
            tool_type="internal",
        )


plugin = TokenlessPlugin()
