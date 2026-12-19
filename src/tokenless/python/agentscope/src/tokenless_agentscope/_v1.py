"""AgentScope 1.x integration for the complete Tokenless lifecycle."""

from __future__ import annotations

import copy
import functools
import inspect
import json
import logging
from collections.abc import Iterable, Mapping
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
    ToolContract,
    build_tool_contracts,
    retrieve_tool_declaration,
)


logger = logging.getLogger(__name__)

_MAX_PENDING_OPTIMIZATIONS = 1024


def _is_sequence_iterable(value: Any) -> bool:
    return isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray, Mapping))


def _tool_schema_name(schema: Any) -> str | None:
    if not isinstance(schema, Mapping):
        return None
    function = schema.get("function")
    if not isinstance(function, Mapping):
        return None
    name = function.get("name")
    if isinstance(name, str) and name:
        return name
    return None


def _callable_name(tool_func: Any) -> str | None:
    target = tool_func
    while isinstance(target, functools.partial):
        target = target.func
    name = getattr(target, "__name__", None)
    if isinstance(name, str) and name:
        return name
    return None


def _normalized_tool_use_id(raw_id: Any) -> str | None:
    if isinstance(raw_id, str) and raw_id:
        return raw_id
    return None


def _extract_prompt_context(args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> Any:
    if args:
        return args[0]
    if kwargs.get("messages") is not None:
        return kwargs["messages"]
    return kwargs.get("prompt", "")


def _serialize_visible_context(prompt: Any) -> str:
    try:
        return json.dumps(prompt, ensure_ascii=False, default=str)
    except (TypeError, ValueError, RecursionError):
        try:
            return repr(prompt)
        except Exception:
            return ""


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

    def record_output_optimization(
        self,
        tool_use_id: str,
        optimization: OutputOptimization,
    ) -> None:
        """Record a non-default PreTool optimization while bounding stale entries."""
        if optimization is OutputOptimization.NONE:
            self.output_optimizations.pop(tool_use_id, None)
            return
        if (
            tool_use_id not in self.output_optimizations
            and len(self.output_optimizations) >= _MAX_PENDING_OPTIMIZATIONS
        ):
            oldest_id = next(iter(self.output_optimizations))
            del self.output_optimizations[oldest_id]
        self.output_optimizations[tool_use_id] = optimization

    def register_tool_function(self, tool_func: Any, *args: Any, **kwargs: Any) -> None:
        """Chain application postprocessing with Tokenless for every tool."""
        bound = inspect.signature(super().register_tool_function).bind_partial(
            tool_func, *args, **kwargs
        )
        var_kw_param = next(
            (
                param_name
                for param_name, param in bound.signature.parameters.items()
                if param.kind is inspect.Parameter.VAR_KEYWORD
            ),
            None,
        )
        arguments = dict(bound.arguments)
        if var_kw_param is not None:
            variadic = arguments.get(var_kw_param)
            if isinstance(variadic, dict):
                arguments = {**variadic, **arguments}
        schema = arguments.get("json_schema")
        name = _tool_schema_name(schema)
        if name is None:
            func_name = arguments.get("func_name")
            name = (
                func_name
                if isinstance(func_name, str) and func_name
                else _callable_name(tool_func)
            )
        if name == self._integration.config.retrieve_tool_name:
            if self._retrieve_function is not None and tool_func is not self._retrieve_function:
                raise ValueError(f"Tool name {name!r} is reserved for Tokenless retrieval")
        else:
            self._integration.contract_for(name)
            postprocessor = self._wrap_postprocessor(arguments.get("postprocess_func"))
            if "postprocess_func" in bound.signature.parameters:
                bound.arguments["postprocess_func"] = postprocessor
            elif var_kw_param is not None:
                bound.arguments.setdefault(var_kw_param, {})["postprocess_func"] = postprocessor
            else:
                raise TypeError("Toolkit.register_tool_function must accept postprocess_func")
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
        if tools is None:
            self._toolkit.visible_markers = frozenset()
            return await self._model(*args, **kwargs)
        attribution = self._integration._attribution()
        if not _is_sequence_iterable(tools):
            self._toolkit.visible_markers = frozenset()
            self._integration._before_model_failures += 1
            logger.warning(
                "tokenless: before_model received non-iterable tools (%s); "
                "preserving original model call (failures=%d)",
                type(tools).__name__,
                self._integration._before_model_failures,
            )
            return await self._model(*args, **kwargs)
        if isinstance(tools, (list, tuple)):
            raw_tools = tools
            fallback_kwargs = kwargs
        else:
            raw_tools = list(tools)
            fallback_kwargs = {**kwargs, "tools": raw_tools}
        retrieve_name = self._integration.config.retrieve_tool_name
        model_tools = [
            tool for tool in raw_tools if _tool_schema_name(tool) != retrieve_name
        ]
        prompt = _extract_prompt_context(args, kwargs)
        try:
            transformed = await self._integration.sdk.before_model(
                BeforeModelRequest(
                    tools=tuple(model_tools),
                    visible_context=_serialize_visible_context(prompt),
                    capabilities=BeforeModelCapabilities(
                        replace_tools=True,
                        recovery=RecoveryMethod.tool(retrieve_name),
                    ),
                    attribution=attribution,
                )
            )
            if not _is_sequence_iterable(transformed.tools):
                raise TypeError("Core returned non-iterable BeforeModel tools")
            if not _is_sequence_iterable(transformed.visible_markers):
                raise TypeError("Core returned non-iterable BeforeModel visible_markers")
            transformed_tools = list(transformed.tools)
            visible_markers = frozenset(transformed.visible_markers)
        except Exception:
            # SDK/version failures cannot abort model calls; fail open with the
            # original tools and clear markers so stale turns cannot authorize retrieval.
            self._toolkit.visible_markers = frozenset()
            self._integration._before_model_failures += 1
            logger.exception(
                "tokenless: before_model failed; preserving original model call (failures=%d)",
                self._integration._before_model_failures,
            )
            return await self._model(*args, **fallback_kwargs)
        transformed_tools.append(self._integration._retrieve_declaration.as_function_tool())
        next_kwargs = dict(kwargs)
        next_kwargs["tools"] = transformed_tools
        self._toolkit.visible_markers = visible_markers
        return await self._model(*args, **next_kwargs)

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
        self._before_model_failures = 0
        self._pre_tool_failures = 0
        self._post_tool_failures = 0
        self._retrieve_failures = 0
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
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be a non-empty string")
        if self._installed_agent is agent:
            if self._session_id != session_id:
                raise ValueError("Tokenless session_id cannot change after installation")
            return
        if self._installed_agent is not None:
            raise ValueError("A TokenlessAgentScope instance can be installed on only one Agent")
        if not isinstance(getattr(agent, "toolkit", None), _TokenlessToolkit):
            raise TypeError("AgentScope 1.x requires integration.create_toolkit()")
        if not hasattr(agent, "model") or not callable(
            getattr(agent, "register_instance_hook", None)
        ):
            raise TypeError("AgentScope 1.x integration requires a ReActAgent-compatible object")

        toolkit = agent.toolkit
        if toolkit._integration is not self:
            raise ValueError("The Agent toolkit belongs to a different Tokenless integration")

        original_model = agent.model
        previous_toolkit_agent = toolkit._agent
        previous_toolkit_session = toolkit._session_id
        model_wrapped = False
        try:
            agent.model = _ModelProxy(self, toolkit, original_model)
            model_wrapped = True
            agent.register_instance_hook("pre_acting", "tokenless", self._before_acting)
            toolkit.bind(agent, session_id)
            self._installed_agent = agent
            self._session_id = session_id
        except BaseException:
            self._installed_agent = None
            self._session_id = None
            toolkit._agent = previous_toolkit_agent
            toolkit._session_id = previous_toolkit_session
            if model_wrapped:
                agent.model = original_model
            raise

    def contract_for(self, tool_name: Any) -> ToolContract:
        """Returns the explicit lifecycle contract for a registered tool."""
        if not isinstance(tool_name, str) or not tool_name:
            raise ValueError("registered tool must have a non-empty name")
        try:
            return self._tool_contracts[tool_name]
        except KeyError as error:
            raise ValueError(
                f"Tool {tool_name!r} requires an explicit Tokenless ToolContract"
            ) from error

    async def _before_acting(self, agent: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(kwargs, Mapping):
            return kwargs
        raw_tool_call = kwargs.get("tool_call")
        if not isinstance(raw_tool_call, Mapping):
            return kwargs
        tool_name = raw_tool_call.get("name")
        if tool_name == self.config.retrieve_tool_name:
            return kwargs
        if not isinstance(tool_name, str) or tool_name not in self._tool_contracts:
            # Unknown or malformed tool names belong to AgentScope's Toolkit error path.
            return kwargs
        contract = self._tool_contracts[tool_name]
        try:
            tool_call = copy.deepcopy(dict(raw_tool_call))
        except Exception:
            tool_call = dict(raw_tool_call)
        toolkit = getattr(agent, "toolkit", None)
        tokenless_toolkit = toolkit if isinstance(toolkit, _TokenlessToolkit) else None
        tool_use_id = _normalized_tool_use_id(tool_call.get("id"))
        raw_input = tool_call.get("input")
        if not isinstance(raw_input, Mapping):
            # Fail open: Tokenless must never be the component that raises on a
            # malformed tool_call. Forward the payload untouched and clear any stale
            # optimization state for this call id.
            if tokenless_toolkit is not None and tool_use_id is not None:
                tokenless_toolkit.output_optimizations.pop(tool_use_id, None)
            return {**kwargs, "tool_call": tool_call}
        arguments = dict(raw_input)
        optimization = OutputOptimization.NONE
        if contract.command_field is not None and self.config.rtk_enabled:
            if tool_use_id is None:
                tool_call["input"] = arguments
                return {**kwargs, "tool_call": tool_call}
            attribution = self._attribution(tool_use_id)
            try:
                transformed = await self.sdk.pre_tool(
                    PreToolRequest(
                        tool_name=tool_name,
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
                if not isinstance(transformed.arguments, Mapping):
                    raise TypeError("Core returned non-mapping PreTool arguments")
                if not isinstance(transformed.output_optimization, OutputOptimization):
                    raise TypeError("Core returned invalid PreTool output_optimization")
                arguments = dict(transformed.arguments)
                optimization = transformed.output_optimization
            except Exception:
                self._pre_tool_failures += 1
                logger.exception(
                    "tokenless: pre_tool failed for %s; preserving original arguments "
                    "(failures=%d, tool_use_id=%r)",
                    tool_name,
                    self._pre_tool_failures,
                    tool_use_id,
                )
                if tokenless_toolkit is not None:
                    tokenless_toolkit.output_optimizations.pop(tool_use_id, None)
                tool_call["input"] = arguments
                return {**kwargs, "tool_call": tool_call}
        tool_call["input"] = arguments
        if tokenless_toolkit is not None and tool_use_id is not None:
            tokenless_toolkit.record_output_optimization(tool_use_id, optimization)
        return {**kwargs, "tool_call": tool_call}

    async def _after_tool(
        self,
        toolkit: _TokenlessToolkit,
        tool_call: dict[str, Any],
        response: ToolResponse,
    ) -> ToolResponse:
        if not getattr(response, "is_last", True):
            return response
        if not isinstance(tool_call, Mapping):
            return response
        tool_name = tool_call.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return response
        tool_use_id = _normalized_tool_use_id(tool_call.get("id"))
        # Keep installation checks outside the fail-open boundary.
        attribution = self._attribution(tool_use_id)
        optimization = (
            toolkit.output_optimizations.pop(tool_use_id, OutputOptimization.NONE)
            if tool_use_id is not None
            else OutputOptimization.NONE
        )
        contract = self._tool_contracts.get(tool_name)
        if contract is None or tool_use_id is None:
            return response
        raw_content = getattr(response, "content", None)
        if not _is_sequence_iterable(raw_content):
            return response
        blocks = list(raw_content)
        status = self._status(response)
        command = None
        raw_input = tool_call.get("input")
        recovery_allowed = isinstance(raw_input, Mapping)
        if contract.command_field is not None and recovery_allowed:
            command = raw_input.get(contract.command_field)
        recovery = (
            RecoveryMethod.tool(self.config.retrieve_tool_name)
            if recovery_allowed
            and status == ToolResultStatus.SUCCESS
            and optimization == OutputOptimization.NONE
            else RecoveryMethod()
        )
        replacements: dict[int, TextBlock] = {}
        extra_contexts: list[str] = []
        for index, block in enumerate(blocks):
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
                            recovery=recovery,
                            replace_with_text=True,
                        ),
                        attribution=attribution,
                        command=command if isinstance(command, str) else None,
                    )
                )
                if not isinstance(transformed.output, str):
                    raise TypeError("Core returned non-string PostTool output")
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
            if (
                isinstance(transformed.additional_context, str)
                and transformed.additional_context
                and transformed.additional_context not in extra_contexts
            ):
                extra_contexts.append(transformed.additional_context)
            if transformed.output != text:
                replacements[index] = TextBlock(type="text", text=transformed.output)
        content = [replacements.get(index, block) for index, block in enumerate(blocks)]
        for extra in extra_contexts:
            content.append(TextBlock(type="text", text=extra))
        if content == blocks:
            return response
        return replace(response, content=content)

    def _build_retrieve_tool(self, toolkit: _TokenlessToolkit) -> Any:
        async def retrieve(hash_or_marker: str) -> ToolResponse:
            attribution = self._attribution()
            if not isinstance(hash_or_marker, str) or not hash_or_marker.strip():
                return ToolResponse(
                    content=[
                        TextBlock(
                            type="text",
                            text="Error: hash_or_marker must be a non-empty string",
                        )
                    ]
                )
            try:
                response = await self.sdk.retrieve(
                    RetrieveRequest(
                        hash_or_marker,
                        toolkit.visible_markers,
                        attribution,
                    )
                )
                if not isinstance(response.payload, str):
                    raise TypeError("Core returned non-string Retrieve payload")
            except TokenlessError as error:
                return ToolResponse(content=[TextBlock(type="text", text=f"Error: {error}")])
            except Exception as error:
                self._retrieve_failures += 1
                logger.exception(
                    "tokenless: retrieve failed for %r (failures=%d)",
                    hash_or_marker,
                    self._retrieve_failures,
                )
                return ToolResponse(content=[TextBlock(type="text", text=f"Error: {error}")])
            return ToolResponse(content=[TextBlock(type="text", text=response.payload)])

        retrieve.__name__ = self.config.retrieve_tool_name
        retrieve.__qualname__ = self.config.retrieve_tool_name
        retrieve.__doc__ = self._retrieve_declaration.description
        return retrieve

    def _attribution(self, tool_use_id: str | None = None) -> Attribution:
        if self._installed_agent is None or self._session_id is None:
            raise RuntimeError("TokenlessAgentScope must be installed before use")
        return Attribution(str(self._installed_agent.name), self._session_id, tool_use_id)

    @staticmethod
    def _status(response: ToolResponse) -> ToolResultStatus:
        if getattr(response, "is_interrupted", False):
            return ToolResultStatus.INTERRUPTED
        metadata = getattr(response, "metadata", None)
        if isinstance(metadata, Mapping) and metadata.get("success") is False:
            return ToolResultStatus.ERROR
        raw_content = getattr(response, "content", None)
        if _is_sequence_iterable(raw_content):
            for block in raw_content:
                if not isinstance(block, Mapping) or block.get("type") != "text":
                    continue
                text = block.get("text")
                if isinstance(text, str) and text.lstrip().startswith("Error:"):
                    return ToolResultStatus.ERROR
        return ToolResultStatus.SUCCESS
