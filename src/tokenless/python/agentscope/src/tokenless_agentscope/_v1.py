"""AgentScope 1.x integration for the complete Tokenless lifecycle."""

from __future__ import annotations

import copy
import inspect
import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from agentscope.message import TextBlock
from agentscope.tool import Toolkit, ToolResponse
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
    AdapterContext,
    ToolContract,
    build_tool_contracts,
    retrieve_tool_declaration,
    tool_schema_name,
)


logger = logging.getLogger(__name__)


def _tool_call_id(raw_id: Any) -> str | None:
    # Match the host's exact identifier across both hooks, never a synthesized ID.
    return raw_id if isinstance(raw_id, str) and raw_id.strip() else None


class _TokenlessToolkit(Toolkit):
    """Toolkit that applies Tokenless to current and future registrations."""

    def __init__(self, integration: TokenlessAgentScope) -> None:
        super().__init__()
        self._integration = integration
        self._agent: Any | None = None
        self._session_id: str | None = None
        self.visible_markers: frozenset[str] = frozenset()
        self.output_optimizations: dict[str, OutputOptimization] = {}
        self._retrieve_function: Any | None = None

    def bind(self, agent: Any, session_id: str) -> None:
        """Bind execution attribution after the Agent is constructed."""
        self._agent = agent
        self._session_id = session_id

    def register_tool_function(self, tool_func: Any, *args: Any, **kwargs: Any) -> None:
        """Chain application postprocessing with Tokenless for every tool."""
        bound = inspect.signature(super().register_tool_function).bind_partial(
            tool_func, *args, **kwargs
        )
        arguments = bound.arguments
        variadic = arguments.get("kwargs")
        if isinstance(variadic, dict):
            arguments = {**variadic, **arguments}
        schema = arguments.get("json_schema")
        name = (
            tool_schema_name(schema)
            if isinstance(schema, Mapping)
            else arguments.get("func_name") or getattr(tool_func, "__name__", None)
        )
        if name == self._integration.config.retrieve_tool_name:
            if self._retrieve_function is not None and tool_func is not self._retrieve_function:
                raise ValueError(f"Tool name {name!r} is reserved for Tokenless retrieval")
        else:
            self._integration.contract_for(name)
            postprocessor = self._wrap_postprocessor(arguments.get("postprocess_func"))
            if "postprocess_func" in bound.signature.parameters:
                bound.arguments["postprocess_func"] = postprocessor
            else:
                bound.arguments.setdefault("kwargs", {})["postprocess_func"] = postprocessor
        super().register_tool_function(*bound.args, **bound.kwargs)
        if name == self._integration.config.retrieve_tool_name:
            self._retrieve_function = tool_func

    def _wrap_postprocessor(self, previous: Any) -> Any:
        async def postprocess(tool_call: dict[str, Any], response: ToolResponse) -> ToolResponse:
            if previous is not None:
                processed = previous(tool_call, response)
                if inspect.isawaitable(processed):
                    processed = await processed
                if processed is not None:
                    response = processed
            return await self._integration._after_tool(self, tool_call, response)

        return postprocess


class _ModelProxy:
    """Delegate an AgentScope model while transforming only its tool schemas."""

    def __init__(self, integration: TokenlessAgentScope, toolkit: _TokenlessToolkit, model: Any):
        object.__setattr__(self, "_integration", integration)
        object.__setattr__(self, "_toolkit", toolkit)
        object.__setattr__(self, "_model", model)

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        tools = kwargs.get("tools")
        if tools is not None:
            retrieve_name = self._integration.config.retrieve_tool_name
            model_tools = [tool for tool in tools if tool_schema_name(tool) != retrieve_name]
            prompt = args[0] if args else kwargs.get("messages", kwargs.get("prompt", ""))
            transformed = await self._integration.sdk.before_model(
                BeforeModelRequest(
                    tools=tuple(model_tools),
                    visible_context=json.dumps(prompt, ensure_ascii=False, default=str),
                    capabilities=BeforeModelCapabilities(
                        replace_tools=True,
                        recovery=RecoveryMethod.tool(retrieve_name),
                    ),
                    attribution=self._integration._attribution(),
                )
            )
            model_tools = list(transformed.tools)
            model_tools.append(self._integration._retrieve_declaration.as_function_tool())
            kwargs = dict(kwargs)
            kwargs["tools"] = model_tools
            self._toolkit.visible_markers = self._integration._adapter_context.visible_markers(
                transformed.visible_markers
            )
        return await self._model(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._model, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in {"_integration", "_toolkit", "_model"}:
            object.__setattr__(self, name, value)
        else:
            setattr(self._model, name, value)


class TokenlessAgentScope:
    """Stable Tokenless entry point for AgentScope 1.x agents."""

    def __init__(
        self,
        config: TokenlessConfig | None = None,
        *,
        tool_contracts: Mapping[str, ToolContract] | None = None,
    ) -> None:
        self.config = config or TokenlessConfig()
        self.sdk = TokenlessSdk(self.config)
        self._adapter_context = AdapterContext()
        self._post_tool_failures = 0
        self._missing_call_id_reported = False
        self._tool_contracts = build_tool_contracts(tool_contracts)
        self._retrieve_declaration = retrieve_tool_declaration(self.config.retrieve_tool_name)
        self._installed_agent: Any | None = None
        self._session_id: str | None = None

    def create_toolkit(self) -> Toolkit:
        """Create the required Toolkit and register marker-scoped retrieval."""
        toolkit = _TokenlessToolkit(self)
        retrieve = self._build_retrieve_tool(toolkit)
        toolkit.register_tool_function(
            retrieve,
            json_schema=self._retrieve_declaration.as_function_tool(),
        )
        return toolkit

    def install(self, agent: Any, *, session_id: str) -> None:
        """Bind one Agent, its model boundary, and acting hook."""
        if not isinstance(session_id, str) or not session_id or session_id != session_id.strip():
            raise ValueError(
                "session_id must be a non-empty string without surrounding whitespace"
            )
        if self._installed_agent is agent:
            if self._session_id != session_id:
                raise ValueError("Tokenless session_id cannot change after installation")
            return
        if self._installed_agent is not None:
            raise ValueError("A TokenlessAgentScope instance can be installed on only one Agent")
        if not isinstance(getattr(agent, "toolkit", None), _TokenlessToolkit):
            raise TypeError("AgentScope 1.x requires integration.create_toolkit()")
        if not hasattr(agent, "model") or not hasattr(agent, "register_instance_hook"):
            raise TypeError("AgentScope 1.x integration requires a ReActAgent-compatible object")

        toolkit = agent.toolkit
        if toolkit._integration is not self:
            raise ValueError("The Agent toolkit belongs to a different Tokenless integration")
        original_model = agent.model
        agent.model = _ModelProxy(self, toolkit, original_model)
        try:
            agent.register_instance_hook("pre_acting", "tokenless", self._before_acting)
        except BaseException:
            agent.model = original_model
            raise
        self._installed_agent = agent
        self._session_id = session_id
        toolkit.bind(agent, session_id)

    def contract_for(self, tool_name: Any) -> ToolContract:
        """Returns the explicit lifecycle contract for a registered tool."""
        if not isinstance(tool_name, str) or not tool_name or tool_name != tool_name.strip():
            raise ValueError("registered tool must have a non-empty name without padding")
        try:
            return self._tool_contracts[tool_name]
        except KeyError as error:
            raise ValueError(
                f"Tool {tool_name!r} requires an explicit Tokenless ToolContract"
            ) from error

    async def _before_acting(self, agent: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
        raw_call = kwargs.get("tool_call")
        if not isinstance(raw_call, Mapping):
            return kwargs
        if raw_call.get("name") == self.config.retrieve_tool_name:
            return kwargs
        tool_call = copy.deepcopy(dict(raw_call))
        contract = self.contract_for(tool_call.get("name"))
        call_id = _tool_call_id(tool_call.get("id"))
        raw_input = tool_call.get("input")
        if not isinstance(raw_input, Mapping) or call_id is None:
            # Malformed input still allows lossless PostTool with a usable ID.
            # Without an ID neither hook can attribute the call.
            if call_id is not None:
                agent.toolkit.output_optimizations.pop(call_id, None)
            return {**kwargs, "tool_call": tool_call}
        arguments = dict(raw_input)
        optimization = OutputOptimization.NONE
        if contract.command_field is not None and self.config.rtk_enabled:
            transformed = await self.sdk.pre_tool(
                PreToolRequest(
                    tool_name=tool_call["name"],
                    arguments=arguments,
                    command_field=contract.command_field,
                    capabilities=PreToolCapabilities(
                        replace_arguments=True,
                        block_and_suggest=False,
                    ),
                    attribution=self._attribution(call_id),
                )
            )
            if transformed.action is PreToolAction.BLOCK_AND_SUGGEST:
                raise RuntimeError("Core returned block_and_suggest without host capability")
            arguments = transformed.arguments
            optimization = transformed.output_optimization
        tool_call["input"] = arguments
        agent.toolkit.output_optimizations[call_id] = optimization
        return {**kwargs, "tool_call": tool_call}

    async def _after_tool(
        self,
        toolkit: _TokenlessToolkit,
        tool_call: dict[str, Any],
        response: ToolResponse,
    ) -> ToolResponse:
        if not response.is_last:
            return response
        tool_name = tool_call.get("name")
        contract = self.contract_for(tool_name)
        call_id = _tool_call_id(tool_call.get("id"))
        attribution = self._attribution(call_id)
        if call_id is None:
            level = logging.DEBUG if self._missing_call_id_reported else logging.WARNING
            self._missing_call_id_reported = True
            logger.log(
                level,
                "tokenless: skipping PostTool for %s; expected a non-blank "
                "string tool-call id",
                tool_name,
            )
            return response
        status = self._status(response)
        optimization = toolkit.output_optimizations.pop(call_id, OutputOptimization.NONE)
        command = None
        raw_input = tool_call.get("input")
        if contract.command_field is not None and isinstance(raw_input, Mapping):
            command = raw_input.get(contract.command_field)
        replacements: dict[int, TextBlock] = {}
        extra_context: str | None = None
        for index, block in enumerate(response.content):
            if not isinstance(block, Mapping) or block.get("type") != "text":
                continue
            text = block.get("text")
            if not isinstance(text, str):
                continue
            try:
                transformed = await self.sdk.post_tool(
                    PostToolRequest(
                        result_kind=ResultKind.TOOL,
                        tool_name=tool_name,
                        content=text,
                        status=status,
                        content_origin=contract.content_origin,
                        output_optimization=optimization,
                        capabilities=PostToolCapabilities(
                            replace_output=True,
                            recovery=(
                                RecoveryMethod.tool(self.config.retrieve_tool_name)
                                if status == ToolResultStatus.SUCCESS
                                and optimization == OutputOptimization.NONE
                                else RecoveryMethod()
                            ),
                            replace_with_text=True,
                        ),
                        attribution=attribution,
                        command=command if isinstance(command, str) else None,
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
            if transformed.output != text:
                replacements[index] = TextBlock(type="text", text=transformed.output)
        content = [replacements.get(index, block) for index, block in enumerate(response.content)]
        if extra_context is not None:
            content.append(TextBlock(type="text", text=extra_context))
        if content == response.content:
            return response
        return replace(response, content=content)

    def _build_retrieve_tool(self, toolkit: _TokenlessToolkit) -> Any:
        async def retrieve(hash_or_marker: str) -> ToolResponse:
            attribution = self._attribution()
            if not isinstance(hash_or_marker, str) or not hash_or_marker.strip():
                msg = "Error: hash_or_marker must be a non-empty string"
                return ToolResponse(content=[TextBlock(type="text", text=msg)])
            try:
                response = await self.sdk.retrieve(
                    RetrieveRequest(hash_or_marker, toolkit.visible_markers, attribution)
                )
                if not isinstance(response.payload, str):
                    raise TypeError("Core retrieve response payload must be a string")
            except TokenlessError as error:
                return ToolResponse(content=[TextBlock(type="text", text=f"Error: {error}")])
            except Exception as error:
                logger.exception("tokenless: retrieve failed for %r", hash_or_marker)
                return ToolResponse(content=[TextBlock(type="text", text=f"Error: {error}")])
            return ToolResponse(content=[TextBlock(type="text", text=response.payload)])

        retrieve.__name__ = self.config.retrieve_tool_name
        retrieve.__qualname__ = self.config.retrieve_tool_name
        retrieve.__doc__ = self._retrieve_declaration.description
        return retrieve

    def _attribution(self, tool_use_id: str | None = None) -> Attribution:
        if self._installed_agent is None or self._session_id is None:
            raise RuntimeError("TokenlessAgentScope must be installed before use")
        return Attribution(
            self._adapter_context.agent_id(self._installed_agent), self._session_id, tool_use_id
        )

    @staticmethod
    def _status(response: ToolResponse) -> ToolResultStatus:
        if response.is_interrupted:
            return ToolResultStatus.INTERRUPTED
        if isinstance(response.metadata, Mapping) and response.metadata.get("success") is False:
            return ToolResultStatus.ERROR
        for block in response.content:
            if not isinstance(block, Mapping) or block.get("type") != "text":
                continue
            text = block.get("text")
            if isinstance(text, str) and text.lstrip().startswith("Error:"):
                return ToolResultStatus.ERROR
        return ToolResultStatus.SUCCESS
