"""AgentScope 2.x integration for the complete Tokenless lifecycle."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping, MutableMapping
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar

from agentscope.message import TextBlock, ToolResultState
from agentscope.middleware import MiddlewareBase
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import ToolBase, ToolChunk, Toolkit, ToolResponse
from anolisa_tokenless import (
    Attribution,
    BeforeModelCapabilities,
    BeforeModelRequest,
    OutputOptimization,
    PostToolCapabilities,
    PostToolRequest,
    PreToolAction,
    PreToolCapabilities,
    PreToolRequest,
    RecoveryMethod,
    ResultKind,
    RetrieveRequest,
    TokenlessConfig,
    TokenlessError,
    TokenlessSdk,
    ToolResultStatus,
)

from tokenless_agentscope._contracts import (
    RetrieveToolDeclaration,
    ToolContract,
    build_tool_contracts,
    retrieve_tool_declaration,
)

logger = logging.getLogger(__name__)

_STATE_KEY = "anolisa_tokenless"


_DEFAULT_AGENT_ID = "unknown"
_NO_SESSION_STATE_ERROR = "Tokenless has no marker state for this session."
_LOGGED_STATE_WARNINGS: set[str] = set()


def _warn_state_once(key: str, message: str, *args: Any) -> None:
    if key in _LOGGED_STATE_WARNINGS:
        logger.debug(message, *args)
        return
    _LOGGED_STATE_WARNINGS.add(key)
    logger.warning(message, *args)


def _session_id_from_state(state: Any) -> str:
    session_id = getattr(state, "session_id", None)
    return session_id if isinstance(session_id, str) and session_id else ""


def _markers_from_middle_context(middle_context: Any) -> frozenset[str] | None:
    if not isinstance(middle_context, Mapping):
        return None
    entry = middle_context.get(_STATE_KEY)
    if not isinstance(entry, Mapping) or "visible_markers" not in entry:
        return None
    values = entry["visible_markers"]
    if isinstance(values, Iterable) and not isinstance(values, (str, bytes, bytearray)):
        markers: list[str] = []
        dropped = False
        for item in values:
            if isinstance(item, str):
                markers.append(item)
            else:
                dropped = True
        if dropped:
            _warn_state_once(
                "non_str_visible_markers",
                "tokenless: ignored non-string entries in middle_context visible_markers",
            )
        return frozenset(markers)
    _warn_state_once(
        "invalid_visible_markers",
        "tokenless: ignoring malformed visible_markers (%s); falling back to session state",
        type(values).__name__,
    )
    return None


def _agent_from_middle_context(middle_context: Any) -> str | None:
    if not isinstance(middle_context, Mapping):
        return None
    entry = middle_context.get(_STATE_KEY)
    if isinstance(entry, Mapping):
        agent_id = entry.get("agent_id")
        if isinstance(agent_id, str) and agent_id:
            return agent_id
    return None


def _marker_state(
    state: Any,
    session_markers: dict[str, frozenset[str]],
    *,
    session_id: str | None = None,
) -> frozenset[str]:
    sid = _session_id_from_state(state) if session_id is None else session_id
    middle_context = getattr(state, "middle_context", None)
    if isinstance(middle_context, MutableMapping):
        context_markers = _markers_from_middle_context(middle_context)
        if context_markers is not None:
            return context_markers
        if sid and sid in session_markers:
            return session_markers[sid]
        return frozenset()
    if sid and sid in session_markers:
        return session_markers[sid]
    context_markers = _markers_from_middle_context(middle_context)
    if context_markers is not None:
        return context_markers
    return frozenset()


def _agent_state(
    state: Any,
    session_agents: dict[str, str],
    *,
    session_id: str | None = None,
) -> str:
    sid = _session_id_from_state(state) if session_id is None else session_id
    middle_context = getattr(state, "middle_context", None)
    if isinstance(middle_context, MutableMapping):
        context_agent = _agent_from_middle_context(middle_context)
        if context_agent is not None:
            return context_agent
        fallback = session_agents.get(sid) if sid else None
        if isinstance(fallback, str) and fallback:
            return fallback
    else:
        fallback = session_agents.get(sid) if sid else None
        if isinstance(fallback, str) and fallback:
            return fallback
        context_agent = _agent_from_middle_context(middle_context)
        if context_agent is not None:
            return context_agent
    _warn_state_once(
        "default_agent_id",
        "tokenless: missing agent_id in state for session %r; falling back to %r",
        sid,
        _DEFAULT_AGENT_ID,
    )
    return _DEFAULT_AGENT_ID


def _set_marker_state(
    state: Any,
    markers: frozenset[str],
    agent_id: str,
    session_markers: dict[str, frozenset[str]],
    session_agents: dict[str, str],
) -> None:
    sid = _session_id_from_state(state)
    middle_context = getattr(state, "middle_context", None)
    if isinstance(middle_context, MutableMapping):
        middle_context[_STATE_KEY] = {
            "visible_markers": sorted(markers),
            "agent_id": agent_id,
        }
        if sid:
            session_markers.pop(sid, None)
            session_agents.pop(sid, None)
        return
    if middle_context is not None:
        _warn_state_once(
            "non_mutable_middle_context",
            "tokenless: middle_context (%s) is not mutable; storing marker state in session cache",
            type(middle_context).__name__,
        )
    if sid:
        session_markers[sid] = markers
        session_agents[sid] = agent_id


class _RetrieveToolMixin:
    """Shared retrieval behavior across the AgentScope 2.x Tool ABI change."""

    name = "tokenless_retrieve"
    description = ""
    input_schema: ClassVar[dict[str, Any]] = {}
    is_concurrency_safe = True
    is_read_only = True
    is_state_injected = True
    is_external_tool = False
    is_mcp = False
    mcp_name = None

    def __init__(
        self,
        sdk: TokenlessSdk,
        declaration: RetrieveToolDeclaration,
        session_markers: dict[str, frozenset[str]],
        session_agents: dict[str, str],
    ) -> None:
        super().__init__()
        self._sdk = sdk
        self.name = declaration.name
        self.description = declaration.description
        self.input_schema = declaration.input_schema
        self._session_markers = session_markers
        self._session_agents = session_agents

    async def check_permissions(
        self, tool_input: dict[str, Any], context: Any
    ) -> PermissionDecision:
        del tool_input, context
        return PermissionDecision(
            behavior=PermissionBehavior.ALLOW,
            message="Tokenless retrieval is a read-only, marker-scoped operation.",
        )

    async def _retrieve(self, hash_or_marker: str, state: Any) -> ToolChunk:
        session_id = _session_id_from_state(state)
        if not session_id:
            _warn_state_once(
                "missing_session_id",
                "tokenless: retrieve called without a non-empty session_id",
            )
            return ToolChunk(
                content=[TextBlock(text=_NO_SESSION_STATE_ERROR)],
                state=ToolResultState.ERROR,
            )
        try:
            attribution = Attribution(
                _agent_state(state, self._session_agents, session_id=session_id),
                session_id,
            )
            visible_markers = _marker_state(
                state, self._session_markers, session_id=session_id
            )
            response = await self._sdk.retrieve(
                RetrieveRequest(
                    hash_or_marker,
                    visible_markers,
                    attribution,
                )
            )
        except TokenlessError as error:
            return ToolChunk(
                content=[TextBlock(text=str(error))],
                state=ToolResultState.ERROR,
            )
        except Exception as error:
            logger.exception(
                "tokenless: retrieve failed unexpectedly for session %r",
                session_id,
            )
            return ToolChunk(
                content=[TextBlock(text=f"Tokenless retrieve failed: {error}")],
                state=ToolResultState.ERROR,
            )
        return ToolChunk(content=[TextBlock(text=response.payload)])


class _LegacyRetrieveTool(_RetrieveToolMixin, ToolBase):
    """Retrieval tool for AgentScope 2.0.0 through 2.0.2."""

    async def __call__(self, hash_or_marker: str, _agent_state: Any) -> ToolChunk:
        return await self._retrieve(hash_or_marker, _agent_state)


class _ModernRetrieveTool(_RetrieveToolMixin, ToolBase):
    """Retrieval tool for AgentScope 2.0.3 and later."""

    async def call(self, hash_or_marker: str, _agent_state: Any) -> ToolChunk:
        return await self._retrieve(hash_or_marker, _agent_state)


def _new_retrieve_tool(
    sdk: TokenlessSdk,
    declaration: RetrieveToolDeclaration,
    session_markers: dict[str, frozenset[str]],
    session_agents: dict[str, str],
) -> ToolBase:
    tool_type = _ModernRetrieveTool if hasattr(ToolBase, "call") else _LegacyRetrieveTool
    return tool_type(sdk, declaration, session_markers, session_agents)


class TokenlessMiddleware(MiddlewareBase):
    """Apply all Tokenless lifecycles to AgentScope 2.x."""

    def __init__(
        self,
        *,
        data_dir: str | os.PathLike[str] | None = None,
        retrieve_tool_name: str = "tokenless_retrieve",
        rtk_enabled: bool = True,
        tool_contracts: Mapping[str, ToolContract] | None = None,
        _config: TokenlessConfig | None = None,
    ) -> None:
        config = _config or TokenlessConfig(
            data_dir=data_dir,
            retrieve_tool_name=retrieve_tool_name,
            rtk_enabled=rtk_enabled,
        )
        self.config = config
        self.data_dir = config.data_dir
        self.retrieve_tool_name = config.retrieve_tool_name
        self._tool_contracts = build_tool_contracts(tool_contracts)
        self.sdk = TokenlessSdk(config)
        self._post_tool_failures = 0
        self._session_markers: dict[str, frozenset[str]] = {}
        self._session_agents: dict[str, str] = {}
        self._retrieve_declaration = retrieve_tool_declaration(self.retrieve_tool_name)
        self._retrieve_tool = _new_retrieve_tool(
            self.sdk,
            self._retrieve_declaration,
            self._session_markers,
            self._session_agents,
        )

    @property
    def retrieve_tool(self) -> ToolBase:
        """Return the retrieval tool paired with this middleware runtime."""
        return self._retrieve_tool

    async def list_tools(self) -> list[ToolBase]:
        """Return the static retrieval tool owned by this middleware."""
        return [self._retrieve_tool]

    async def register_tools(self, toolkit: Toolkit) -> None:
        """Register retrieval when the installed Toolkit supports mutation."""
        existing = await toolkit.get_tool(self.retrieve_tool_name)
        if existing is self._retrieve_tool:
            return
        if existing is not None:
            raise ValueError(
                f"Toolkit already contains a different '{self.retrieve_tool_name}' tool"
            )
        add_tool = getattr(toolkit, "add_tool", None)
        if add_tool is None:
            raise RuntimeError(
                "This AgentScope Toolkit cannot be mutated; construct it with "
                "Toolkit(tools=[..., middleware.retrieve_tool])."
            )
        await add_tool(self._retrieve_tool)

    async def on_model_call(
        self,
        agent: Any,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., Any],
    ) -> Any:
        """Compress schemas and retain the exact marker authorization set."""
        tools = []
        for tool in input_kwargs["tools"]:
            name = tool.get("function", {}).get("name")
            if name == self.retrieve_tool_name:
                continue
            if name is not None:
                self.contract_for(name)
            tools.append(tool)
        agent_id = str(agent.name)
        transformed = await self.sdk.before_model(
            BeforeModelRequest(
                tools=tuple(tools),
                visible_context=json.dumps(
                    input_kwargs["messages"], ensure_ascii=False, default=str
                ),
                capabilities=BeforeModelCapabilities(
                    replace_tools=True,
                    recovery=RecoveryMethod.tool(self.retrieve_tool_name),
                ),
                attribution=Attribution(agent_id, agent.state.session_id),
            )
        )
        _set_marker_state(
            agent.state,
            transformed.visible_markers,
            agent_id,
            self._session_markers,
            self._session_agents,
        )
        tools = list(transformed.tools)
        tools.append(self._retrieve_declaration.as_function_tool())
        return await next_handler(**{**input_kwargs, "tools": tools})

    async def on_acting(
        self,
        agent: Any,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., AsyncGenerator[Any, None]],
    ) -> AsyncGenerator[Any, None]:
        """Rewrite copied calls and transform only their final response."""
        source = input_kwargs["tool_call"]
        if source.name == self.retrieve_tool_name:
            async for item in next_handler(**input_kwargs):
                yield item
            return

        contract = self.contract_for(source.name)
        attribution = Attribution(str(agent.name), agent.state.session_id, source.id)
        try:
            arguments = json.loads(source.input)
            if not isinstance(arguments, dict):
                raise TypeError("AgentScope tool input must decode to a JSON object")
        except (json.JSONDecodeError, TypeError):
            # AgentScope repairs malformed tool arguments upstream, but the
            # raw string still reaches the middleware. Raising here kills
            # the whole agent reply; instead fail open: forward the call
            # untransformed and keep lossless-only output handling.
            async for item in next_handler(**input_kwargs):
                if isinstance(item, ToolResponse):
                    yield await self._after_response(
                        item,
                        source.name,
                        contract,
                        OutputOptimization.NONE,
                        attribution,
                        None,
                    )
                else:
                    yield item
            return
        optimization = OutputOptimization.NONE
        forwarded = source
        if contract.command_field is not None and self.config.rtk_enabled:
            transformed = await self.sdk.pre_tool(
                PreToolRequest(
                    tool_name=source.name,
                    arguments=arguments,
                    command_field=contract.command_field,
                    capabilities=PreToolCapabilities(
                        replace_arguments=True,
                        block_and_suggest=False,
                    ),
                    attribution=attribution,
                )
            )
            if transformed.action is PreToolAction.BLOCK_AND_SUGGEST:
                raise RuntimeError("Core returned block_and_suggest without host capability")
            optimization = transformed.output_optimization
            arguments = transformed.arguments
            forwarded = source.model_copy(
                update={
                    "input": json.dumps(
                        arguments,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                }
            )
        command = None
        if contract.command_field is not None:
            command = arguments.get(contract.command_field)
        async for item in next_handler(**{**input_kwargs, "tool_call": forwarded}):
            if isinstance(item, ToolResponse):
                yield await self._after_response(
                    item,
                    source.name,
                    contract,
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
        contract: ToolContract,
        optimization: OutputOptimization,
        attribution: Attribution,
        command: str | None,
    ) -> ToolResponse:
        status = self._status(response.state)
        replacements: dict[int, TextBlock] = {}
        extra_context: str | None = None
        for index, block in enumerate(response.content):
            if not isinstance(block, TextBlock):
                continue
            try:
                transformed = await self.sdk.post_tool(
                    PostToolRequest(
                        result_kind=ResultKind.TOOL,
                        tool_name=tool_name,
                        content=block.text,
                        status=status,
                        content_origin=contract.content_origin,
                        output_optimization=optimization,
                        capabilities=PostToolCapabilities(
                            replace_output=True,
                            recovery=(
                                RecoveryMethod.tool(self.retrieve_tool_name)
                                if status == ToolResultStatus.SUCCESS
                                and optimization == OutputOptimization.NONE
                                else RecoveryMethod()
                            ),
                            replace_with_text=True,
                        ),
                        attribution=attribution,
                        command=command,
                    )
                )
            except Exception:
                # SDK/version failures cannot abort completed host tool calls.
                # Earlier stash writes remain unreferenced: no partial markers escape.
                self._post_tool_failures += 1
                logger.exception(
                    "tokenless: post_tool failed for %s; preserving original result "
                    "(failures=%d, tool_use_id=%r)",
                    tool_name,
                    self._post_tool_failures,
                    attribution.tool_use_id,
                )
                return response
            extra_context = extra_context or transformed.additional_context
            if transformed.output != block.text:
                replacements[index] = block.model_copy(update={"text": transformed.output})
        content = [replacements.get(index, block) for index, block in enumerate(response.content)]
        if extra_context is not None:
            content.append(TextBlock(text=extra_context))
        if content == response.content:
            return response
        return response.model_copy(update={"content": content})

    def contract_for(self, tool_name: Any) -> ToolContract:
        """Returns the explicit lifecycle contract for a model-visible tool."""
        if not isinstance(tool_name, str) or not tool_name:
            raise ValueError("model-visible tool must have a non-empty name")
        try:
            return self._tool_contracts[tool_name]
        except KeyError as error:
            raise ValueError(
                f"Tool {tool_name!r} requires an explicit Tokenless ToolContract"
            ) from error

    @staticmethod
    def _status(state: ToolResultState) -> ToolResultStatus:
        return {
            ToolResultState.SUCCESS: ToolResultStatus.SUCCESS,
            ToolResultState.ERROR: ToolResultStatus.ERROR,
            ToolResultState.INTERRUPTED: ToolResultStatus.INTERRUPTED,
            ToolResultState.DENIED: ToolResultStatus.DENIED,
        }[state]


class TokenlessAgentScope:
    """Stable Tokenless entry point for AgentScope 2.x applications."""

    def __init__(
        self,
        config: TokenlessConfig | None = None,
        *,
        tool_contracts: Mapping[str, ToolContract] | None = None,
    ) -> None:
        self.config = config or TokenlessConfig()
        self._tool_contracts = tool_contracts
        self.middleware = TokenlessMiddleware(
            _config=self.config,
            tool_contracts=tool_contracts,
        )

    @property
    def tools(self) -> list[ToolBase]:
        """Return tools to include in ``Toolkit(tools=...)``."""
        return [self.middleware.retrieve_tool]

    @property
    def middlewares(self) -> list[MiddlewareBase]:
        """Return middlewares to include in the Agent constructor."""
        return [self.middleware]

    def app_options(self) -> dict[str, Callable[..., Any]]:
        """Return AgentScope App factories with isolated session storage."""
        if not hasattr(ToolBase, "call"):
            raise RuntimeError(
                "AgentScope App integration requires AgentScope 2.0.3 or later; "
                "direct Agent integration remains supported."
            )
        if self.config.data_dir is None:
            raise ValueError("TokenlessConfig.data_dir is required for AgentScope App")

        def new_middleware(user_id: str, agent_id: str, session_id: str) -> TokenlessMiddleware:
            config = replace(
                self.config,
                data_dir=self._app_data_dir(user_id, agent_id, session_id),
            )
            return TokenlessMiddleware(
                _config=config,
                tool_contracts=self._tool_contracts,
            )

        async def middleware_factory(
            user_id: str, agent_id: str, session_id: str
        ) -> list[MiddlewareBase]:
            return [new_middleware(user_id, agent_id, session_id)]

        return {"extra_agent_middlewares": middleware_factory}

    def _app_data_dir(self, user_id: str, agent_id: str, session_id: str) -> Path:
        identity = json.dumps(
            [user_id, agent_id, session_id], ensure_ascii=False, separators=(",", ":")
        )
        key = hashlib.sha256(identity.encode()).hexdigest()
        return Path(self.config.data_dir) / "agentscope-app" / key
